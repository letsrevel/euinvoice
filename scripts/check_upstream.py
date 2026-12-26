"""Report pins in ``manifest.toml`` that are behind their upstream (plan §8, 5.3).

Run nightly by ``.github/workflows/nightly.yaml`` (job ``upstream``), which opens a tracker issue when
this exits non-zero. Usage::

    GH_TOKEN=$(gh auth token) uv run python scripts/check_upstream.py

Output: one line per finding. ``DRIFT`` names a newer upstream release, tag, commit or published file;
``PRERELEASE`` a release marked prerelease that was published after the pinned one; ``WARN`` a file that
a government host refused to serve us (HTTP 403, sent to GitHub runner IPs); ``ERROR``
a source that could not be checked.

Exit codes: 0 every pin is current (``WARN`` allowed), 1 at least one ``DRIFT`` / ``PRERELEASE``, 2 at least
one ``ERROR`` (an upstream could not be queried, the pinned release is missing upstream, a manifest source has no
check, or the script itself crashed). Errors take precedence, and nothing ever passes silently. A ``WARN``
alone exits 0 (a blocked host says nothing about the pin), but it is always printed (and annotated on the
GitHub run page). Only a 403 from the FatturaPA XSD hosts is a ``WARN``. That includes a source whose checks
are all blocked (the pin is unverified that run), because both FatturaPA hosts block the runners.
A GitHub API, Codeberg or docs.peppol.eu 403 stays an ``ERROR``, as does a sha256 mismatch (``DRIFT``) or any
other HTTP error.

Only stdlib ``urllib`` + ``json``. ``GH_TOKEN`` (if set) is sent as a bearer token to api.github.com
only; redirects are not followed, so it can never leave that host.
"""

import email.message
import hashlib
import json
import os
import re
import sys
import traceback
import typing as t
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime

from euinvoice.validation.artifacts import Source, load_manifest

GITHUB_API = "https://api.github.com"
CODEBERG_API = "https://codeberg.org/api/v1"
PEPPOL_DOCS = "https://docs.peppol.eu/poacc/billing/3.0"
_TIMEOUT_S = 30
# Hosts known to 403 GitHub runner IPs (since 2026-12-17). Anything else answering 403 (Codeberg, docs.peppol.eu,
# api.github.com) is a real ERROR: an allow-list, so a new blocker never silently downgrades another check.
_BLOCKABLE_HOSTS = ("https://www.agenziaentrate.gov.it/", "https://www.fatturapa.gov.it/")
_USER_AGENT = "euinvoice-check-upstream (+https://github.com/letsrevel/euinvoice)"
# ponytail: first page of releases / tags only (newest first; GitHub max 100, Gitea default max 50).
# A pinned release that falls off it is reported as ERROR ("not found"); paginate via Link if that happens.
_FIRST_PAGE = {GITHUB_API: "per_page=100", CODEBERG_API: "limit=50"}

Strategy = t.Literal["releases", "newer-tag", "head", "published-sha256", "release-notes", "static"]
Kind = t.Literal["DRIFT", "PRERELEASE"]
Get = t.Callable[[str], bytes]


@dataclass(frozen=True, slots=True)
class Check:
    """One way of detecting that a manifest source is behind upstream.

    Attributes:
        strategy: ``releases``: find the pinned release (tag ``tag_prefix + version``, drafts excluded)
            in the release list and report every release published after it; prereleases as
            ``PRERELEASE``. ``newer-tag``: report a tag that parses as a version greater than the pin.
            ``head``: the default-branch HEAD commit must start with the pinned (abbreviated) commit.
            ``published-sha256``: the file at ``url`` must have sha256 ``sha256``. ``release-notes``:
            report when the first ``<h2 id="_version_…">`` at ``url`` is a version greater than the pin.
            ``static``: frozen upstream, not checked.
        api: API base URL (GitHub, or Codeberg's Gitea API, which has the same release fields).
        repo: ``owner/name`` on that host.
        tag_prefix: Prefix of the release tag before the pinned version.
        url: Document URL for ``published-sha256`` and ``release-notes``.
        sha256: Expected sha256 for ``published-sha256``.
        ignore_tags: Tags to ignore when using the ``releases`` strategy. A release matching one of
            these tags will not be reported as DRIFT even if published after the pinned release.
    """

    strategy: Strategy
    api: str = GITHUB_API
    repo: str = ""
    tag_prefix: str = ""
    url: str = ""
    sha256: str = ""
    ignore_tags: tuple[str, ...] = ()


def _releases(
    repo: str,
    tag_prefix: str,
    api: str = GITHUB_API,
    ignore_tags: tuple[str, ...] = (),
) -> tuple[Check, ...]:
    return (Check("releases", api=api, repo=repo, tag_prefix=tag_prefix, ignore_tags=ignore_tags),)


# CEN stays at 1.3.16 until validation-1.3.17.1 is published (#142, #147; decision renewed 2026-12-26): 1.3.17
# rejects Greek EL VAT ids (BR-CO-09, ConnectingEurope/eInvoicing-EN16931#532), which Peppol's GR-R-003
# requires of Greek suppliers. The fix (commit 07682d71) is merged upstream but not released. The match is on the
# exact tag, so 1.3.17.1 and every later release still show up as DRIFT. ponytail: remove ignore_tags from both
# CEN entries when #147 is resolved.
_CEN_HELD: tuple[str, ...] = ("validation-1.3.17",)

# Every manifest source needs an entry; a missing one is an ERROR, so a new pin cannot go unchecked.
# GitHub's /releases/latest is not used: it is picked by date or a manual flag and skips prereleases
# (CEN 1.2.2 only ever existed as a prerelease; 1.3.15 was cut from a branch).
CHECKS: dict[str, tuple[Check, ...]] = {
    "cen-ubl": _releases("ConnectingEurope/eInvoicing-EN16931", "validation-", ignore_tags=_CEN_HELD),
    "cen-cii": _releases("ConnectingEurope/eInvoicing-EN16931", "validation-", ignore_tags=_CEN_HELD),
    "xrechnung-schematron": _releases("itplr-kosit/xrechnung-schematron", "v"),
    "xrechnung-testsuite": _releases("itplr-kosit/xrechnung-testsuite", "v"),
    "xrechnung-validator-configuration": _releases("itplr-kosit/validator-configuration-xrechnung", "v"),
    # Peppol now tags its releases (3.1.0 is tag 3.1.0; 3.0.21 was tagged later, not at the old pin), so
    # the tag is the authority: "a tag above the pinned version" is drift. The docs.peppol.eu rule file is
    # NOT compared by hash any more: the docs site lags the tags (2026-12-04: it still serves the 3.0.22
    # file and release notes while the pin is 3.1.0), so a hash of the pinned file can never match it. The
    # release-notes heading only counts when it is AHEAD of the pin (an announced release without a tag
    # yet, as 3.0.21 was); a lagging heading is not drift.
    "peppol-bis": (
        Check("release-notes", url=f"{PEPPOL_DOCS}/release-notes/"),
        Check("newer-tag", repo="OpenPEPPOL/peppol-bis-invoice-3"),
    ),
    # Pinned to a master commit: any newer commit on the default branch is drift by definition.
    "zugferd-corpus": (Check("head", repo="ZUGFeRD/corpus"),),
    # Moved to Codeberg and archived there in favour of SchXslt2. Archived means no new 1.x releases are
    # expected, but the check is one cheap request and would catch an un-archive.
    "schxslt": _releases("SchXslt/schxslt", "v", api=CODEBERG_API),
    # OASIS UBL 2.1 OS is a frozen standard; there is nothing newer to pin under that name.
    "ubl-2_1": (Check("static"),),
    # The pin is Agenzia Entrate's copy; the SdI portal publishes the same schema under a versioned path. Both
    # must keep serving the pinned bytes (fatturapa.gov.it answers 200 without a redirect, verified 2026-10-07).
    # ponytail: a new FatturaPA version gets a new file name, which neither check sees; the AE "Specifiche
    # tecniche" page would have to be scraped for that. Bump together with manifest.toml.
    # ponytail: both hosts 403 GitHub runner IPs (run 50025591629), so on the nightly this source is a WARN
    # (pin unverified that night), not an ERROR: accepted blind spot, the XSD changes rarely. Ceiling: a changed
    # file goes unseen while both hosts block us; upgrade path is a mirror the runners can reach.
    "fatturapa-xsd": (
        Check(
            "published-sha256",
            url="https://www.agenziaentrate.gov.it/portale/documents/d/guest/schema_vfpr12_v1-2-3",
            sha256="152944f6eef9f5d69ef6e955ee173b32142b00a8c1c5222fc97dfab5910e8a8c",
        ),
        Check(
            "published-sha256",
            url="https://www.fatturapa.gov.it/export/documenti/fatturapa/v1.4/Schema_VFPR12_v1.2.3.xsd",
            sha256="152944f6eef9f5d69ef6e955ee173b32142b00a8c1c5222fc97dfab5910e8a8c",
        ),
    ),
}

_VERSION = re.compile(r"v?(\d+(?:\.\d+)*)")
_RELEASE_NOTES_H2 = re.compile(r'<h2 id="(_version_(\d+(?:_\d+)*)[^"]*)"')


class UpstreamError(Exception):
    """An upstream could not be queried or answered unexpectedly."""


class UpstreamBlockedError(UpstreamError):
    """A government XSD host answered HTTP 403: it refuses our (runner) IP, which says nothing about the pin."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect (urllib then raises HTTPError), so the token stays on the API host."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: t.IO[bytes],
        code: int,
        msg: str,
        headers: email.message.Message,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirects())


def get(url: str) -> bytes:
    """GET ``url`` (https only, no redirects) and return the body.

    Args:
        url: https URL of an API endpoint or a published document.

    Returns:
        The response body.

    Raises:
        UpstreamBlockedError: HTTP 403 from one of ``_BLOCKABLE_HOSTS``.
        UpstreamError: Non-https URL, network or HTTP error (including any redirect).
    """
    if not url.startswith("https://"):
        raise UpstreamError(f"refusing non-https URL {url}")
    headers = {"User-Agent": _USER_AGENT}
    token = os.environ.get("GH_TOKEN")
    if token and url.startswith(GITHUB_API + "/"):
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)  # ruff: ignore[suspicious-url-open-usage] - https enforced above
    try:
        with _OPENER.open(request, timeout=_TIMEOUT_S) as response:
            return t.cast(bytes, response.read())
    except urllib.error.HTTPError as exc:
        exc.close()  # an HTTPError holds the response body; release it (ResourceWarning otherwise)
        if exc.code == 403 and url.startswith(_BLOCKABLE_HOSTS):
            raise UpstreamBlockedError(f"GET {url} failed: {exc}") from exc
        raise UpstreamError(f"GET {url} failed: {exc}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise UpstreamError(f"GET {url} failed: {exc}") from exc


def _json(fetch: Get, url: str) -> t.Any:
    try:
        return json.loads(fetch(url))
    except ValueError as exc:
        raise UpstreamError(f"GET {url}: not JSON: {exc}") from exc


def _list(data: t.Any, url: str) -> list[t.Any]:
    if not isinstance(data, list):
        raise UpstreamError(f"unexpected response from {url}: not a list")
    return data


def _field(data: t.Any, key: str, url: str) -> str:
    """Return ``data[key]`` as a string or raise UpstreamError for an unexpected payload."""
    value = data.get(key) if isinstance(data, dict) else None
    if not isinstance(value, str):
        raise UpstreamError(f"unexpected response from {url}: no string {key!r}")
    return value


def _published(release: t.Any, url: str) -> datetime:
    text = _field(release, "published_at", url)
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise UpstreamError(f"unexpected response from {url}: published_at {text!r}") from exc


def _version_tuple(text: str) -> tuple[int, ...] | None:
    match = _VERSION.fullmatch(text)
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def _check_releases(source: Source, check: Check, fetch: Get) -> list[tuple[Kind, str]]:
    url = f"{check.api}/repos/{check.repo}/releases?{_FIRST_PAGE[check.api]}"
    releases = [r for r in _list(_json(fetch, url), url) if not (isinstance(r, dict) and r.get("draft") is True)]
    pinned_tag = check.tag_prefix + source.version
    pinned = next((r for r in releases if _field(r, "tag_name", url) == pinned_tag), None)
    if pinned is None:
        raise UpstreamError(f"pinned release {pinned_tag!r} not found in {url}")
    pinned_at = _published(pinned, url)
    # Accepted (issue #45): a maintenance release on an older line published after the pin is DRIFT too.
    # Per-source ignore_tags allows deliberate holds on specific releases (e.g., awaiting ecosystem adoption).
    newer = [
        r
        for r in releases
        if r is not pinned and _published(r, url) > pinned_at and _field(r, "tag_name", url) not in check.ignore_tags
    ]
    return [
        (
            "PRERELEASE" if r.get("prerelease") is True else "DRIFT",
            f"{_field(r, 'tag_name', url)} (published {_field(r, 'published_at', url)})",
        )
        for r in sorted(newer, key=lambda r: _published(r, url))
    ]


def _pinned_tuple(source: Source) -> tuple[int, ...]:
    pinned = _version_tuple(source.version)
    if pinned is None:
        raise UpstreamError(f"pinned version {source.version!r} is not numeric")
    return pinned


def _check_newer_tag(source: Source, check: Check, fetch: Get) -> list[tuple[Kind, str]]:
    url = f"{check.api}/repos/{check.repo}/tags?{_FIRST_PAGE[check.api]}"
    pinned = _pinned_tuple(source)
    names = [_field(tag, "name", url) for tag in _list(_json(fetch, url), url)]
    newest = max(((v, name) for name in names if (v := _version_tuple(name))), default=None)
    return [("DRIFT", f"tag {newest[1]}")] if newest and newest[0] > pinned else []


def _check_head(source: Source, check: Check, fetch: Get) -> list[tuple[Kind, str]]:
    base = f"{check.api}/repos/{check.repo}"
    branch = _field(_json(fetch, base), "default_branch", base)
    url = f"{base}/commits/{branch}"
    sha = _field(_json(fetch, url), "sha", url)
    return [] if sha.startswith(source.version) else [("DRIFT", f"{branch}@{sha[:12]}")]


def _check_published_sha256(source: Source, check: Check, fetch: Get) -> list[tuple[Kind, str]]:
    digest = hashlib.sha256(fetch(check.url)).hexdigest()
    return [] if digest == check.sha256 else [("DRIFT", f"{check.url} changed (sha256 {digest})")]


def _check_release_notes(source: Source, check: Check, fetch: Get) -> list[tuple[Kind, str]]:
    match = _RELEASE_NOTES_H2.search(fetch(check.url).decode("utf-8", "replace"))
    if match is None:
        raise UpstreamError(f'no <h2 id="_version_..."> heading in {check.url}')
    pinned = _pinned_tuple(source)
    # "_version_3_0_22_hotfix" -> (3, 0, 22): the suffix after the numbers is dropped for the comparison.
    announced = _version_tuple(match.group(2).replace("_", ".")) or pinned  # group 2 is always numeric
    # A hotfix keeps the version number (Peppol: "_version_3_1_0_hotfix"), so the pinned numbers with a suffix
    # also count as drift: the pinned tag may have been moved or its rules changed.
    hotfix_of_pin = announced == pinned and match.group(1) != "_version_" + source.version.replace(".", "_")
    return [("DRIFT", f"release notes now start with {match.group(1)}")] if announced > pinned or hotfix_of_pin else []


_STRATEGIES: dict[Strategy, t.Callable[[Source, Check, Get], list[tuple[Kind, str]]]] = {
    "releases": _check_releases,
    "newer-tag": _check_newer_tag,
    "head": _check_head,
    "published-sha256": _check_published_sha256,
    "release-notes": _check_release_notes,
    "static": lambda source, check, fetch: [],  # frozen upstream; also keeps a mixed tuple from raising
}


def findings(source: Source, check: Check, fetch: Get = get) -> list[tuple[Kind, str]]:
    """Return what is newer upstream than ``source`` according to ``check`` (empty when current).

    Args:
        source: The pinned manifest source.
        check: How to query its upstream (``static`` never finds anything).
        fetch: Body GET function (:func:`get`; replaced in tests).

    Raises:
        UpstreamError: The upstream could not be queried, answered unexpectedly, or lacks the pin.
    """
    return _STRATEGIES[check.strategy](source, check, fetch)


def _check_source(
    name: str, source: Source, checks: tuple[Check, ...], fetch: Get
) -> tuple[list[tuple[Kind, str]], bool, int]:
    """Run every check of one source; print WARN / ERROR lines; return (findings, failed, blocked checks)."""
    found: list[tuple[Kind, str]] = []
    failed = False
    warned = 0
    for check in checks:
        try:
            found += findings(source, check, fetch)
        except UpstreamBlockedError as exc:
            message = f"{name}: upstream blocked us (HTTP 403), not checked ({check.strategy}): {exc}"
            print(f"WARN       {message}")
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning title=upstream check blocked::{message}")
            warned += 1
        except UpstreamError as exc:
            print(f"ERROR      {name}: could not check upstream ({check.strategy}): {exc}")
            failed = True
    if warned == len(checks):
        message = f"{name}: every upstream check was blocked, the pin is unverified this run"
        print(f"WARN       {message}")
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::warning title=upstream pin unverified::{message}")
    return found, failed, warned


def run(fetch: Get = get, sources: t.Mapping[str, Source] | None = None) -> int:
    """Check every manifest source, print one line per finding, and return the exit code.

    Args:
        fetch: Body GET function.
        sources: Manifest to check; defaults to the packaged ``manifest.toml``.

    Returns:
        0 when every pin is current (WARN alone included), 1 on DRIFT / PRERELEASE, 2 when any source could
        not be checked.
    """
    sources = load_manifest() if sources is None else sources
    behind = errors = blocked = 0
    for name, source in sources.items():
        checks = CHECKS.get(name)
        if checks is None:
            print(f"ERROR      {name}: no upstream check defined; add it to CHECKS in {__file__}")
            errors += 1
            continue
        if all(check.strategy == "static" for check in checks):
            print(f"static     {name} {source.version}: frozen upstream, not checked")
            continue
        found, failed, warned = _check_source(name, source, checks, fetch)
        for kind, what in found:
            print(f"{kind:<10} {name}: pinned {source.version}, upstream has {what}")
        if not found and not failed and not warned:
            print(f"ok         {name} {source.version}")
        behind += bool(found)
        errors += failed
        blocked += warned
    print(f"\n{behind} source(s) behind upstream, {errors} source(s) could not be checked, {blocked} check(s) blocked.")
    return 2 if errors else (1 if behind else 0)


def main(fetch: Get = get) -> int:
    """Run :func:`run`, turning any unexpected exception into exit code 2.

    Exit 1 means drift to the nightly workflow, so a crash must never surface as Python's default 1.

    Args:
        fetch: Body GET function.

    Returns:
        The :func:`run` exit code, or 2 if it raised.
    """
    try:
        return run(fetch)
    except Exception as exc:  # any crash is reported as ERROR, never as drift
        traceback.print_exc()  # stderr: keep the stack in the nightly log
        print(f"ERROR      check_upstream crashed: {type(exc).__name__}: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
