"""Shared fixtures for diagtui's tests.

The disk floor. ``logging_.start()`` refuses a capture when the session
folder's filesystem has less than the floor free (5 GB, or
``DIAGTUI_DISK_FLOOR_GB``). The capture tests write their session under
``tmp_path``, so before this fixture they read the real free space of the
host's temp disk. On a host whose ``/tmp`` is a small tmpfs (2 to 5 GB free)
six of them failed with ``LoggingError``. Their
verdict depended on the bench, not on the code. The same happened when a
developer had ``DIAGTUI_DISK_FLOOR_GB`` set in their shell.

Every test now starts with a roomy disk and the default floor. A test about
the floor stubs ``shutil.disk_usage`` (or sets the variable) itself. Its own
``monkeypatch`` call runs after this fixture, so it wins.

The home folder. The qdb is saved under ``DIAGTUI_HOME`` whatever session
folder a test passes in, so a test that did not set the variable would write to
the real ``~/diagtui``. Every test now starts with it under ``tmp_path``.
"""

from __future__ import annotations

import shutil
from collections import namedtuple

import pytest

_Usage = namedtuple("_Usage", "total used free")
_GiB = 2**30


@pytest.fixture(autouse=True)
def _roomy_disk_default_floor(monkeypatch):
    monkeypatch.delenv("DIAGTUI_DISK_FLOOR_GB", raising=False)
    monkeypatch.setattr(shutil, "disk_usage",
                        lambda path: _Usage(1000 * _GiB, 100 * _GiB, 900 * _GiB))


@pytest.fixture(autouse=True)
def _home_under_tmp_path(tmp_path, monkeypatch):
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
