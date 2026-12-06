"""diagtui.__version__ and the installed package metadata agree.

The version has one copy, in diagtui/__init__.py; pyproject.toml reads it.
Release 2026.11.28 shipped two hand-bumped copies, so the attribute said 0.1.0
while the package said 2026.11.28.
"""
from __future__ import annotations

import importlib.metadata
import re
from pathlib import Path

import pytest

import diagtui


def test_version_is_calver():
    # Unpadded YYYY.M.D, optionally .postN: the form the tag and PyPI share.
    assert re.fullmatch(r"\d{4}\.[1-9]\d?\.[1-9]\d?(\.post\d+)?", diagtui.__version__)


def test_installed_metadata_matches_attribute():
    try:
        installed = importlib.metadata.version("diagtui")
    except importlib.metadata.PackageNotFoundError:
        pytest.skip("diagtui is not installed (running from a source checkout)")
    assert installed == diagtui.__version__


def test_pyproject_reads_the_attribute():
    here = Path(__file__).resolve().parents[1]
    # The public pyproject sits at the root of the public repo and under
    # public/ in the source tree.
    for candidate in (here / "pyproject.toml", here / "public" / "pyproject.toml"):
        if candidate.is_file():
            text = candidate.read_text()
            break
    else:
        pytest.skip("no pyproject.toml next to this package")
    assert 'dynamic = ["version"]' in text
    assert 'version = {attr = "diagtui.__version__"}' in text
    assert not re.search(r'(?m)^version\s*=\s*"', text), "a static version would drift again"
