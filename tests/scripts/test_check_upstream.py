"""scripts/check_upstream.py against a mocked upstream (no network)."""

import email.message
import hashlib
import io
import json
import typing as t
import urllib.error
import urllib.request

import pytest

import check_upstream as cu
from euinvoice.validation.artifacts import Source, load_manifest

GH = "https://api.github.com/repos"
CB = "https://codeberg.org/api/v1/repos"
PEPPOL_NOTES = "https://docs.peppol.eu/poacc/billing/3.0/release-notes/"
PEPPOL_TAGS = f"{GH}/OpenPEPPOL/peppol-bis-invoice-3/tags?per_page=100"
CEN = f"{GH}/ConnectingEurope/eInvoicing-EN16931/releases?per_page=100"
XR_SCH = f"{GH}/itplr-kosit/xrechnung-schematron/releases?per_page=100"
SCHXSLT = f"{CB}/SchXslt/schxslt/releases?limit=50"

FATTURAPA_AE = "https://www.agenziaentrate.gov.it/portale/documents/d/guest/schema_vfpr12_v1-2-3"
FATTURAPA_SDI = "https://www.fatturapa.gov.it/export/documenti/fatturapa/v1.4/Schema_VFPR12_v1.2.3.xsd"
XSD_BYTES = b"<xs:schema>pinned fatturapa</xs:schema>"
REAL_FATTURAPA_CHECKS = cu.CHECKS["fatturapa-xsd"]  # before the autouse fixture swaps the hashes


def rel(tag: str, published: str, *, prerelease: bool = False, draft: bool = False) -> dict[str, t.Any]:
    return {"tag_name": tag, "published_at": published, "prerelease": prerelease, "draft": draft}


# What every upstream answers when all pins in the packaged manifest are current.
CURRENT: dict[str, t.Any] = {
    CEN: [rel("validation-1.3.16", "2026-04-13T12:58:43Z"), rel("validation-1.3.15", "2025-10-20T14:36:27Z")],
    XR_SCH: [rel("v2.6.0", "2026-08-31T10:00:00Z")],
    f"{GH}/itplr-kosit/xrechnung-testsuite/releases?per_page=100": [rel("v2026-08-31", "2026-08-31T10:00:00Z")],
    f"{GH}/itplr-kosit/validator-configuration-xrechnung/releases?per_page=100": [
        rel("v2026-08-31", "2026-08-31T10:00:00Z")
    ],
    PEPPOL_NOTES: b'<h1>Notes</h1><h2 id="_version_3_1_0">Version 3.1.0</h2><h2 id="_version_3_0_22_hotfix">',
    # The pin is the newest tag.
    PEPPOL_TAGS: [{"name": "3.1.0"}, {"name": "3.0.22"}, {"name": "v3.0.20"}, {"name": "not-a-version"}],
    f"{GH}/ZUGFeRD/corpus": {"default_branch": "master"},
    f"{GH}/ZUGFeRD/corpus/commits/master": {"sha": "031269e9c4f15dc1ce79da7e4b3f7dd5d294f059"},
    SCHXSLT: [rel("v1.10.1", "2024-10-18T16:51:57+02:00"), rel("v1.10", "2024-07-24T20:01:57+02:00")],
    FATTURAPA_AE: XSD_BYTES,
    FATTURAPA_SDI: XSD_BYTES,
}


@pytest.fixture(autouse=True)
def _pinned_fatturapa_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the published-sha256 checks at synthetic bytes instead of the real published files."""
    checks = tuple(
        cu.Check("published-sha256", url=c.url, sha256=hashlib.sha256(XSD_BYTES).hexdigest())
        if c.strategy == "published-sha256"
        else c
        for c in cu.CHECKS["fatturapa-xsd"]
    )
    monkeypatch.setitem(cu.CHECKS, "fatturapa-xsd", checks)


def fake(responses: dict[str, t.Any]) -> cu.Get:
    def get(url: str) -> bytes:
        if url not in responses:
            raise cu.UpstreamError(f"GET {url} failed: HTTP Error 404: Not Found")
        body = responses[url]
        if isinstance(body, Exception):
            raise body
        return body if isinstance(body, bytes) else json.dumps(body).encode()

    return get


def run(responses: dict[str, t.Any], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = cu.run(fake(responses))
    return code, capsys.readouterr().out


def test_every_manifest_source_has_a_check() -> None:
    assert set(cu.CHECKS) == set(load_manifest())


def test_peppol_is_checked_by_tag_and_release_notes_not_by_a_published_file_hash() -> None:
    # docs.peppol.eu lags the tags, so a hash of the pinned rule file never matches it (#176, #192).
    assert load_manifest()["peppol-bis"].version == "3.1.0"
    assert [c.strategy for c in cu.CHECKS["peppol-bis"]] == ["release-notes", "newer-tag"]


def test_fatturapa_checks_expect_the_pinned_sha256_at_the_pinned_url_and_its_mirror() -> None:
    pin = load_manifest()["fatturapa-xsd"]
    assert [(c.strategy, c.url, c.sha256) for c in REAL_FATTURAPA_CHECKS] == [
        ("published-sha256", pin.url, pin.sha256),
        ("published-sha256", FATTURAPA_SDI, pin.sha256),
    ]


def test_changed_fatturapa_mirror_is_drift(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run({**CURRENT, FATTURAPA_SDI: XSD_BYTES + b" "}, capsys)
    assert code == 1
    assert f"{FATTURAPA_SDI} changed" in out


def test_up_to_date_exits_0(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run(CURRENT, capsys)
    assert code == 0, out
    assert "DRIFT" not in out
    assert "ERROR" not in out
    assert "static     ubl-2_1 2.1" in out
    assert "ok         peppol-bis 3.1.0" in out
    assert "0 source(s) behind upstream, 0 source(s) could not be checked, 0 check(s) blocked." in out


def test_newer_release_exits_1_and_names_the_version(capsys: pytest.CaptureFixture[str]) -> None:
    responses = {**CURRENT, XR_SCH: [rel("v2.7.0", "2026-12-01T00:00:00Z"), *CURRENT[XR_SCH]]}
    code, out = run(responses, capsys)
    assert code == 1
    assert "DRIFT      xrechnung-schematron: pinned 2.6.0, upstream has v2.7.0 (published 2026-12-01" in out
    assert "1 source(s) behind upstream" in out


def test_release_from_a_branch_is_found_regardless_of_list_order(capsys: pytest.CaptureFixture[str]) -> None:
    # e.g. a later release listed after the pinned one: order does not matter, published_at does.
    # validation-1.3.17 is ignored by cen-ubl and cen-cii; test with 1.3.18 instead.
    responses = {**CURRENT, CEN: [*CURRENT[CEN], rel("validation-1.3.18", "2026-12-01T00:00:00Z")]}
    code, out = run(responses, capsys)
    assert code == 1
    assert "DRIFT      cen-ubl: pinned 1.3.16, upstream has validation-1.3.18" in out
    assert "DRIFT      cen-cii: pinned 1.3.16, upstream has validation-1.3.18" in out


def test_newer_prerelease_is_reported_distinctly(capsys: pytest.CaptureFixture[str]) -> None:
    newer = rel("validation-1.4.0-rc1", "2026-11-01T00:00:00Z", prerelease=True)
    code, out = run({**CURRENT, CEN: [newer, *CURRENT[CEN]]}, capsys)
    assert code == 1
    assert "PRERELEASE cen-ubl: pinned 1.3.16, upstream has validation-1.4.0-rc1" in out
    assert "DRIFT" not in out


def test_drafts_are_ignored(capsys: pytest.CaptureFixture[str]) -> None:
    draft = rel("validation-1.4.0", "2026-11-01T00:00:00Z", draft=True)
    assert run({**CURRENT, CEN: [draft, *CURRENT[CEN]]}, capsys)[0] == 0


def test_codeberg_release_drift(capsys: pytest.CaptureFixture[str]) -> None:
    responses = {**CURRENT, SCHXSLT: [rel("v1.11", "2027-01-01T00:00:00+01:00"), *CURRENT[SCHXSLT]]}
    code, out = run(responses, capsys)
    assert code == 1
    assert "DRIFT      schxslt: pinned 1.10.1, upstream has v1.11" in out


def test_missing_pinned_release_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run({**CURRENT, XR_SCH: [rel("v2.5.0", "2026-01-01T00:00:00Z")]}, capsys)
    assert code == 2
    assert "ERROR      xrechnung-schematron: could not check upstream (releases): " in out
    assert "pinned release 'v2.6.0' not found" in out


@pytest.mark.parametrize(
    "payload",
    [{"not": "a list"}, [{"tag_name": "v2.6.0"}], [{"tag_name": "v2.6.0", "published_at": "yesterday"}]],
)
def test_unexpected_release_payload_is_an_error(payload: t.Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run({**CURRENT, XR_SCH: payload}, capsys)[0] == 2


def test_peppol_docs_unreachable_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    responses = dict(CURRENT)
    del responses[PEPPOL_NOTES]
    code, out = run(responses, capsys)
    assert code == 2
    assert "ERROR      peppol-bis: could not check upstream" in out
    assert "404" in out


def test_new_peppol_release_notes_entry_is_drift(capsys: pytest.CaptureFixture[str]) -> None:
    notes = b'<h2 id="_version_3_1_1_hotfix">Version 3.1.1</h2><h2 id="_version_3_1_0">'
    code, out = run({**CURRENT, PEPPOL_NOTES: notes}, capsys)
    assert code == 1
    assert "DRIFT      peppol-bis: pinned 3.1.0, upstream has release notes now start with _version_3_1_1_hotfix" in out


def test_hotfix_that_keeps_the_pinned_version_number_is_drift(capsys: pytest.CaptureFixture[str]) -> None:
    # Peppol hotfixes keep the version number and are not tagged: only the heading shows them.
    code, out = run({**CURRENT, PEPPOL_NOTES: b'<h2 id="_version_3_1_0_hotfix">'}, capsys)
    assert code == 1
    assert "release notes now start with _version_3_1_0_hotfix" in out


@pytest.mark.parametrize("heading", ["_version_3_0_22_hotfix", "_version_3_1_0"])
def test_peppol_release_notes_at_or_behind_the_pin_are_not_drift(
    heading: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # The docs site lags the tags: on 2026-12-04 it still opened with 3.0.22 while 3.1.0 was tagged and pinned.
    code, out = run({**CURRENT, PEPPOL_NOTES: f'<h2 id="{heading}">'.encode()}, capsys)
    assert code == 0, out


def test_release_notes_without_version_headings_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert run({**CURRENT, PEPPOL_NOTES: b"<html>maintenance</html>"}, capsys)[0] == 2


def test_peppol_pin_is_not_drift_when_newest_tag_is_the_pin_or_older() -> None:
    peppol = load_manifest()["peppol-bis"]
    newer_tag = cu.Check("newer-tag", repo="OpenPEPPOL/peppol-bis-invoice-3")
    assert cu.findings(peppol, newer_tag, fake(CURRENT)) == []
    assert cu.findings(peppol, newer_tag, fake({PEPPOL_TAGS: [{"name": "v3.0.21"}]})) == []


@pytest.mark.parametrize("tag", ["3.1.1", "3.2", "v4.0.0"])
def test_peppol_tag_above_pinned_version_is_drift(tag: str, capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run({**CURRENT, PEPPOL_TAGS: [{"name": "3.1.0"}, {"name": tag}]}, capsys)
    assert code == 1
    assert f"DRIFT      peppol-bis: pinned 3.1.0, upstream has tag {tag}" in out


@pytest.mark.parametrize("payload", [{"not": "a list"}, [{"name": 3}]])
def test_unexpected_tags_payload_is_an_error(payload: t.Any, capsys: pytest.CaptureFixture[str]) -> None:
    assert run({**CURRENT, PEPPOL_TAGS: payload}, capsys)[0] == 2


def test_non_numeric_peppol_pin_is_an_error() -> None:
    source = Source("peppol-bis", "next", "https://example.com/x.zip", "0" * 64, "MIT", ("*",))
    with pytest.raises(cu.UpstreamError, match="not numeric"):
        cu.findings(source, cu.Check("newer-tag", repo="OpenPEPPOL/peppol-bis-invoice-3"), fake(CURRENT))


def test_new_corpus_commit_is_drift(capsys: pytest.CaptureFixture[str]) -> None:
    responses = {**CURRENT, f"{GH}/ZUGFeRD/corpus/commits/master": {"sha": "0123456789abcdef" * 2}}
    code, out = run(responses, capsys)
    assert code == 1
    assert "DRIFT      zugferd-corpus: pinned 031269e9c4f1, upstream has master@0123456789ab" in out


def test_api_error_exits_2_with_distinct_message(capsys: pytest.CaptureFixture[str]) -> None:
    responses = dict(CURRENT)
    del responses[SCHXSLT]
    code, out = run(responses, capsys)
    assert code == 2
    assert "ERROR      schxslt: could not check upstream (releases): GET" in out
    assert "1 source(s) could not be checked" in out


def test_non_json_api_answer_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run({**CURRENT, SCHXSLT: b"<html>"}, capsys)
    assert code == 2
    assert "not JSON" in out


def test_api_error_wins_over_drift(capsys: pytest.CaptureFixture[str]) -> None:
    responses = {**CURRENT, XR_SCH: [rel("v9", "2027-01-01T00:00:00Z"), *CURRENT[XR_SCH]]}
    del responses[SCHXSLT]
    assert run(responses, capsys)[0] == 2


def test_source_without_check_is_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    sources = {"new-thing": Source("new-thing", "1", "https://example.com/x.zip", "0" * 64, "MIT", ("*",))}
    assert cu.run(fake(CURRENT), sources) == 2
    assert "ERROR      new-thing: no upstream check defined" in capsys.readouterr().out


def test_crash_exits_2_not_drift(capsys: pytest.CaptureFixture[str]) -> None:
    # Exit 1 means drift to the nightly workflow; a bug in the script must not look like drift.
    def boom(url: str) -> bytes:
        raise RuntimeError("bug")

    assert cu.main(boom) == 2
    captured = capsys.readouterr()
    assert "ERROR      check_upstream crashed: RuntimeError: bug" in captured.out
    assert "Traceback" in captured.err


def test_main_passes_through_the_run_exit_code(capsys: pytest.CaptureFixture[str]) -> None:
    assert cu.main(fake(CURRENT)) == 0
    assert (
        "0 source(s) behind upstream, 0 source(s) could not be checked, 0 check(s) blocked." in capsys.readouterr().out
    )


def test_findings_for_static_is_empty() -> None:
    source = load_manifest()["ubl-2_1"]
    assert cu.findings(source, cu.Check("static"), fake({})) == []


class _Response(io.BytesIO):
    def __enter__(self) -> "_Response":
        return self


def _capture(monkeypatch: pytest.MonkeyPatch, body: bytes = b"{}") -> list[urllib.request.Request]:
    seen: list[urllib.request.Request] = []

    def open_(request: urllib.request.Request, timeout: float) -> _Response:
        seen.append(request)
        return _Response(body)

    monkeypatch.setattr(cu._OPENER, "open", open_)
    return seen


def test_get_sends_token_to_github_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "secret")
    seen = _capture(monkeypatch, b'{"tag_name": "v1"}')
    assert cu.get(f"{GH}/a/b/releases") == b'{"tag_name": "v1"}'
    cu.get(f"{CB}/a/b/releases")
    cu.get(PEPPOL_NOTES)
    assert seen[0].get_header("Authorization") == "Bearer secret"
    assert seen[1].get_header("Authorization") is None
    assert seen[2].get_header("Authorization") is None


def test_get_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    seen = _capture(monkeypatch)
    cu.get(f"{GH}/a/b")
    assert seen[0].get_header("Authorization") is None


def test_get_rejects_http(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch)
    with pytest.raises(cu.UpstreamError, match="non-https"):
        cu.get("http://api.github.com/repos/a/b")
    assert seen == []


def test_get_wraps_http_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def open_(request: urllib.request.Request, timeout: float) -> _Response:
        raise urllib.error.HTTPError(request.full_url, 403, "rate limit exceeded", email.message.Message(), None)

    monkeypatch.setattr(cu._OPENER, "open", open_)
    with pytest.raises(cu.UpstreamError, match="403"):
        cu.get(f"{GH}/a/b")


def test_get_wraps_network_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def open_(request: urllib.request.Request, timeout: float) -> _Response:
        raise urllib.error.URLError("Name or service not known")

    monkeypatch.setattr(cu._OPENER, "open", open_)
    with pytest.raises(cu.UpstreamError, match="Name or service not known"):
        cu.get(PEPPOL_NOTES)


def test_ignored_tag_is_not_reported() -> None:
    # A release matching ignore_tags is not reported as DRIFT, even if published after the pin.
    ignore_check = cu.Check(
        "releases",
        api=cu.GITHUB_API,
        repo="ConnectingEurope/eInvoicing-EN16931",
        tag_prefix="validation-",
        ignore_tags=("validation-1.3.17",),
    )
    source = Source("test", "1.3.16", "", "", "", ("*",))
    responses = {
        f"{GH}/ConnectingEurope/eInvoicing-EN16931/releases?per_page=100": [
            rel("validation-1.3.17", "2026-11-01T00:00:00Z"),
            rel("validation-1.3.16", "2026-04-13T12:58:43Z"),
        ]
    }
    findings = cu.findings(source, ignore_check, fake(responses))
    assert findings == []


def test_non_ignored_newer_tag_still_reported() -> None:
    # A newer tag not in ignore_tags is still reported even if other tags are ignored.
    ignore_check = cu.Check(
        "releases",
        api=cu.GITHUB_API,
        repo="ConnectingEurope/eInvoicing-EN16931",
        tag_prefix="validation-",
        ignore_tags=("validation-1.3.17",),
    )
    source = Source("test", "1.3.16", "", "", "", ("*",))
    responses = {
        f"{GH}/ConnectingEurope/eInvoicing-EN16931/releases?per_page=100": [
            rel("validation-1.3.18", "2026-12-01T00:00:00Z"),
            rel("validation-1.3.17", "2026-11-01T00:00:00Z"),
            rel("validation-1.3.16", "2026-04-13T12:58:43Z"),
        ]
    }
    findings = cu.findings(source, ignore_check, fake(responses))
    assert len(findings) == 1
    assert findings[0][0] == "DRIFT"
    assert "validation-1.3.18" in findings[0][1]


def test_cen_sources_ignore_validation_1_3_17() -> None:
    # Verify that cen-ubl and cen-cii have ignore_tags=("validation-1.3.17",).
    for source_name in ("cen-ubl", "cen-cii"):
        checks = cu.CHECKS[source_name]
        assert len(checks) == 1
        check = checks[0]
        assert check.strategy == "releases"
        assert check.ignore_tags == ("validation-1.3.17",)


def test_opener_refuses_redirects() -> None:
    request = urllib.request.Request(f"{GH}/a/b")  # ruff: ignore[suspicious-url-open-usage] - constant https URL, never opened
    headers = email.message.Message()
    headers["Location"] = "https://example.com/elsewhere"
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        cu._OPENER.error("https", request, io.BytesIO(), 301, "Moved", headers)
    excinfo.value.close()
    assert excinfo.value.code == 301


def _blocked(url: str) -> cu.UpstreamBlockedError:
    return cu.UpstreamBlockedError(f"GET {url} failed: HTTP Error 403: Forbidden")


def test_blocked_fatturapa_host_is_a_visible_warning_not_a_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    code, out = run({**CURRENT, FATTURAPA_AE: _blocked(FATTURAPA_AE)}, capsys)
    assert code == 0, out
    assert "::warning" not in out
    assert "the pin is unverified" not in out  # the other mirror still verified the pin
    assert "WARN       fatturapa-xsd: upstream blocked us (HTTP 403)" in out
    assert FATTURAPA_AE in out
    assert "ok         fatturapa-xsd" not in out
    assert "ERROR" not in out
    assert "1 check(s) blocked" in out


def test_blocked_host_does_not_hide_a_changed_mirror(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = run({**CURRENT, FATTURAPA_AE: _blocked(FATTURAPA_AE), FATTURAPA_SDI: XSD_BYTES + b" "}, capsys)
    assert code == 1
    assert "WARN       fatturapa-xsd" in out
    assert f"{FATTURAPA_SDI} changed" in out


def test_other_error_still_wins_over_a_warning(capsys: pytest.CaptureFixture[str]) -> None:
    responses = {**CURRENT, FATTURAPA_AE: _blocked(FATTURAPA_AE)}
    del responses[SCHXSLT]
    code, out = run(responses, capsys)
    assert code == 2
    assert "WARN       fatturapa-xsd" in out
    assert "ERROR      schxslt" in out


def test_non_403_http_error_on_fatturapa_host_is_still_an_error(capsys: pytest.CaptureFixture[str]) -> None:
    responses = dict(CURRENT)
    del responses[FATTURAPA_AE]  # the fake answers 404
    code, out = run(responses, capsys)
    assert code == 2
    assert "ERROR      fatturapa-xsd" in out


def test_get_maps_403_from_a_fatturapa_host_to_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    def open_(request: urllib.request.Request, timeout: float) -> _Response:
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", email.message.Message(), None)

    monkeypatch.setattr(cu._OPENER, "open", open_)
    with pytest.raises(cu.UpstreamBlockedError, match="403"):
        cu.get(FATTURAPA_SDI)


def test_get_keeps_api_github_403_a_plain_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def open_(request: urllib.request.Request, timeout: float) -> _Response:
        raise urllib.error.HTTPError(request.full_url, 403, "rate limit exceeded", email.message.Message(), None)

    monkeypatch.setattr(cu._OPENER, "open", open_)
    with pytest.raises(cu.UpstreamError) as info:
        cu.get(f"{GH}/a/b")
    assert not isinstance(info.value, cu.UpstreamBlockedError)


def test_get_sends_an_honest_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch)
    cu.get(FATTURAPA_SDI)
    assert seen[0].get_header("User-agent") == "euinvoice-check-upstream (+https://github.com/letsrevel/euinvoice)"


def test_every_check_of_a_source_blocked_is_a_warning_that_says_the_pin_is_unverified(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Run 50025591629: both FatturaPA hosts 403 the runners; the nightly must still exit 0 (#201).
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    responses = {**CURRENT, FATTURAPA_AE: _blocked(FATTURAPA_AE), FATTURAPA_SDI: _blocked(FATTURAPA_SDI)}
    code, out = run(responses, capsys)
    assert code == 0, out
    assert "WARN       fatturapa-xsd: every upstream check was blocked, the pin is unverified this run" in out
    assert "ERROR" not in out
    assert "2 check(s) blocked" in out
    assert "::warning" not in out  # annotation only on GitHub Actions


def test_all_blocked_warning_is_annotated_on_github_actions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    responses = {**CURRENT, FATTURAPA_AE: _blocked(FATTURAPA_AE), FATTURAPA_SDI: _blocked(FATTURAPA_SDI)}
    code, out = run(responses, capsys)
    assert code == 0
    assert "::warning title=upstream pin unverified::fatturapa-xsd" in out


def test_warning_is_annotated_on_github_actions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _, out = run({**CURRENT, FATTURAPA_AE: _blocked(FATTURAPA_AE)}, capsys)
    assert "::warning title=upstream check blocked::fatturapa-xsd" in out


def test_get_keeps_403_from_other_hosts_a_plain_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def open_(request: urllib.request.Request, timeout: float) -> _Response:
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", email.message.Message(), None)

    monkeypatch.setattr(cu._OPENER, "open", open_)
    for url in (f"{CB}/a/b", PEPPOL_NOTES):
        with pytest.raises(cu.UpstreamError) as info:
            cu.get(url)
        assert not isinstance(info.value, cu.UpstreamBlockedError)
