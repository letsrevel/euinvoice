"""scripts/discord_release.py: message builder and never-fail behaviour (no network)."""

import json
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import discord_release as dr

NOTES = """
### Fixed

- A download that ends early now raises `ArtifactsNotAvailableError`
  instead of an integrity error ([#193](https://github.com/letsrevel/euinvoice/issues/193)).

### Security

- The `[pdf]` extra now requires `pypdf>=6.21.4`.
"""
REPO = "letsrevel/euinvoice"


def test_summary_joins_wrapped_bullets_and_strips_links() -> None:
    lines = dr.summarize(NOTES).splitlines()
    assert lines == [
        "- A download that ends early now raises `ArtifactsNotAvailableError` instead of an integrity error (#193).",
        "- The `[pdf]` extra now requires `pypdf>=6.21.4`.",
    ]


def test_summary_caps_items_and_length() -> None:
    notes = "\n".join(f"- item {n} " + "x" * 300 for n in range(10))
    lines = dr.summarize(notes).splitlines()
    assert len(lines) == 7
    assert lines[0].endswith("…")
    assert len(lines[0]) <= 202
    assert lines[-1] == "…and 4 more in the release notes."


def test_payload_has_links_title_and_no_mentions() -> None:
    payload = dr.build_payload("0.2.2", NOTES, REPO)
    assert payload["allowed_mentions"] == {"parse": []}
    assert "username" not in payload
    assert "avatar_url" not in payload
    embed = payload["embeds"][0]
    assert embed["title"] == "📦 euinvoice v0.2.2 is released!"
    assert "https://github.com/letsrevel/euinvoice/releases/tag/v0.2.2" in embed["description"]
    assert "https://pypi.org/project/euinvoice/0.2.2/" in embed["description"]
    assert len(json.dumps(payload)) < 2000


def test_payload_without_bullets_still_has_links() -> None:
    assert dr.build_payload("1.0.0", "", REPO)["embeds"][0]["description"].startswith("[GitHub release]")


def test_description_is_bounded_for_huge_notes() -> None:
    notes = "\n".join(f"- {'y' * 190}" for _ in range(50))
    assert len(json.dumps(dr.build_payload("1.0.0", notes, REPO))) < 2000


def _notes_file(tmp_path: Path) -> str:
    path = tmp_path / "notes.md"
    path.write_text(NOTES, encoding="utf-8")
    return str(path)


def test_missing_secret_warns_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    assert dr.main(["0.2.2", _notes_file(tmp_path)]) == 0
    assert "::warning::" in capsys.readouterr().out


def test_discord_error_warns_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise urllib.error.URLError("down")

    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/hook")
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert dr.main(["0.2.2", _notes_file(tmp_path)]) == 0
    assert "::warning::" in capsys.readouterr().out


def test_dry_run_prints_payload_and_does_not_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_a: object, **_k: object) -> None:
        pytest.fail("dry run must not post")

    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/hook")
    monkeypatch.setattr(urllib.request, "urlopen", fail)
    assert dr.main(["0.2.2", _notes_file(tmp_path), "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["embeds"][0]["title"].startswith("📦 euinvoice v0.2.2")


def test_post_sends_json_to_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[urllib.request.Request] = []

    class _Resp:
        def __enter__(self) -> "_Resp":
            return self

        def __exit__(self, *_a: object) -> None:
            return None

    def fake(request: urllib.request.Request, timeout: int) -> _Resp:
        seen.append(request)
        return _Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert dr.post("https://discord.example/hook", {"a": 1}) is True
    assert seen[0].full_url == "https://discord.example/hook"
    assert seen[0].data == b'{"a": 1}'


def test_bad_usage_exits_2() -> None:
    assert dr.main([]) == 2


def test_malformed_webhook_url_and_missing_notes_are_non_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "not a url")
    assert dr.main(["0.2.2", _notes_file(tmp_path)]) == 0
    assert dr.main(["0.2.2", str(tmp_path / "missing.md")]) == 0
    assert capsys.readouterr().out.count("::warning::") == 2
