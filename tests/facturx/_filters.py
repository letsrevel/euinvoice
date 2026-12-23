"""Stream filters pypdf cannot decode and reports with an exception outside ``PyPdfError`` (#204)."""

import typing as t

import pytest
from pypdf.errors import DependencyError, DeprecationError

UNREADABLE_FILTERS: t.Final = [
    pytest.param("/NoSuchDecode", NotImplementedError, id="unknown"),
    pytest.param("/Fl", DeprecationError, id="abbreviated"),
    pytest.param("/BrotliDecode", DependencyError, id="missing-dependency"),
]


def hide_brotli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make pypdf see no ``brotli`` package, whether or not one is installed."""
    monkeypatch.setattr("pypdf.filters.find_spec", lambda name: None)
