"""Build (and optionally post) the Discord message for a published euinvoice release.

Run by ``.github/workflows/release.yaml`` (job ``discord``) once the package is on PyPI. Usage::

    uv run python scripts/discord_release.py VERSION NOTES_FILE [--dry-run]

Reads ``DISCORD_WEBHOOK_URL`` and ``GITHUB_REPOSITORY`` from the environment. It never fails the release:
a missing secret or a Discord error prints a warning and exits 0. ``--dry-run`` prints the payload and posts
nothing. The webhook carries its own name and avatar, so none are sent. ``allowed_mentions.parse`` is empty,
so the message cannot ping anyone.
"""

import http.client
import json
import os
import re
import sys
import typing as t
import urllib.error
import urllib.request

_MAX_ITEMS = 6
_MAX_ITEM_CHARS = 200
_DESCRIPTION_LIMIT = 1500  # Discord allows 4096 in an embed description and 2000 in a message; stay well below.
_GREEN = 5763719  # same colour as the deploy posts (infra/notify-discord.sh)
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TIMEOUT_S = 10


def summarize(notes: str) -> str:
    """Condense a CHANGELOG section to at most ``_MAX_ITEMS`` bullet lines.

    Headings are dropped, wrapped bullets are joined, markdown links keep only their text, and each bullet is
    cut at ``_MAX_ITEM_CHARS``. A trailing line counts what was left out.

    Args:
        notes: The body of one CHANGELOG version section.

    Returns:
        The summary, one bullet per line, or an empty string if the section has no bullets.
    """
    items: list[str] = []
    for line in notes.splitlines():
        if line.startswith("- "):
            items.append(line[2:].strip())
        elif line.strip() and not line.startswith("#") and items:
            items[-1] += " " + line.strip()
    items = [_LINK.sub(r"\1", item) for item in items]
    lines = [f"- {i if len(i) <= _MAX_ITEM_CHARS else i[: _MAX_ITEM_CHARS - 1].rstrip() + '…'}" for i in items]
    shown = lines[:_MAX_ITEMS]
    if len(lines) > _MAX_ITEMS:
        shown.append(f"…and {len(lines) - _MAX_ITEMS} more in the release notes.")
    return "\n".join(shown)


def build_payload(version: str, notes: str, repo: str) -> dict[str, t.Any]:
    """Build the Discord webhook payload for a release.

    Args:
        version: Version without the ``v`` prefix, e.g. ``0.2.2``.
        notes: The CHANGELOG section of that version.
        repo: ``owner/name`` of the GitHub repository.

    Returns:
        A JSON-serializable webhook body with one embed and no allowed mentions.
    """
    release_url = f"https://github.com/{repo}/releases/tag/v{version}"
    pypi_url = f"https://pypi.org/project/euinvoice/{version}/"
    links = f"[GitHub release]({release_url}) · [PyPI]({pypi_url})"
    summary = summarize(notes)[:_DESCRIPTION_LIMIT]
    description = f"{summary}\n\n{links}" if summary else links
    return {
        "embeds": [{"title": f"📦 euinvoice v{version} is released!", "description": description, "color": _GREEN}],
        "allowed_mentions": {"parse": []},
    }


def post(webhook_url: str, payload: dict[str, t.Any]) -> bool:
    """POST the payload to Discord; return whether it was accepted."""
    try:
        request = urllib.request.Request(  # ruff: ignore[suspicious-url-open-usage] - the URL is our own https webhook secret
            webhook_url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "User-Agent": "euinvoice-release"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S):  # ruff: ignore[suspicious-url-open-usage]
            return True
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        print(f"::warning::Discord notification failed (non-fatal): {exc}")
        return False


def main(argv: list[str]) -> int:
    """Entry point. Always returns 0 for a valid command line, so the release never fails on Discord."""
    args = [a for a in argv if a != "--dry-run"]
    if len(args) != 2:
        print("usage: discord_release.py VERSION NOTES_FILE [--dry-run]", file=sys.stderr)
        return 2
    version, notes_file = args
    try:
        with open(notes_file, encoding="utf-8") as fh:
            notes = fh.read()
    except OSError as exc:
        print(f"::warning::cannot read {notes_file} (non-fatal): {exc}")
        return 0
    payload = build_payload(version, notes, os.environ.get("GITHUB_REPOSITORY", "letsrevel/euinvoice"))
    if "--dry-run" in argv:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not webhook_url:
        print("::warning::DISCORD_WEBHOOK_URL is not set; skipping the Discord notification")
        return 0
    if post(webhook_url, payload):
        print(f"Discord: notified (v{version})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
