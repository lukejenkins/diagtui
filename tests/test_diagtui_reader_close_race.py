"""Leaving the AT terminal or the GPS view must not crash its reader thread.

Seen live on a Telit LM960A18: Esc in the AT terminal closed the
serial port while the reader thread was inside ``ser.read()``. pyserial's
``close()`` sets ``fd = None``, so the read raised ``TypeError`` (not the
``SerialException``/``OSError`` the reader catches), the thread died, and Python's
default thread excepthook printed the traceback over the curses screen, which a
redraw could not repair. The GPS view had the same shape, and its reader also
writes to a log file that Esc closes.

The fake port below fails the way pyserial does: a read that is still waiting
when the port is closed raises ``TypeError``.
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from diagmunge import ports
from diagmunge.ports import Modem, Port
from diagtui import nmeaview, porttools


class RacyPort:
    """A pyserial stand-in: read() waits its timeout, then fails if closed meanwhile."""

    def __init__(self, timeout=0.1):
        self.timeout, self.fd = timeout, 3
        self.reading = threading.Event()
        self.closed = False

    def read(self, n):
        self.reading.set()
        end = time.monotonic() + self.timeout
        while time.monotonic() < end:
            time.sleep(0.005)
        if self.fd is None:       # what serialposix does: os.read(None, ...)
            raise TypeError("'NoneType' object cannot be interpreted as an integer")
        return b""

    def write(self, b):
        pass

    def close(self):
        self.fd, self.closed = None, True


@pytest.fixture
def thread_errors(monkeypatch):
    errs = []
    monkeypatch.setattr(threading, "excepthook", lambda a: errs.append(a.exc_value))
    return errs


@pytest.fixture
def setup(tmp_path, monkeypatch):
    ser = RacyPort()
    monkeypatch.setattr(ports, "open_port", lambda node, *a, **k: ser)
    monkeypatch.setattr(ports, "close", lambda s: (s.close(), "plain")[1])
    sess = SimpleNamespace(folder=tmp_path, activity=lambda *a, **k: None)
    monkeypatch.setattr(porttools, "_session", lambda m: sess)
    monkeypatch.setattr(nmeaview.store, "open_session", lambda m: sess)
    md = SimpleNamespace(pager=None, view=(30, 90, 20), say=lambda *a, **k: None)
    m = Modem(key="usb:1-1", bus="USB", vendor="Test", product="fake")
    return md, m, ser


def _leave(md, ser):
    assert ser.reading.wait(2.0), "reader never started reading"
    time.sleep(0.02)                  # Esc lands while the read is in progress
    md.pager.keys("ESC")
    time.sleep(0.3)                   # long enough for a late read to fail


def test_leaving_the_at_terminal_mid_read_does_not_crash_the_reader(setup, thread_errors):
    md, m, ser = setup
    porttools.at_terminal(md, m, Port("tty", "/dev/ttyFAKE", "04", role="AT"))
    _leave(md, ser)
    assert thread_errors == []
    assert ser.closed and md.pager is None


def test_leaving_the_gps_view_mid_read_does_not_crash_the_reader(setup, thread_errors):
    from diaggrok import nmea
    md, m, ser = setup
    nmeaview.open_view(md, m, Port("tty", "/dev/ttyFAKE", "01", role="NMEA"), nmea)
    _leave(md, ser)
    assert thread_errors == []
    assert ser.closed and md.pager is None


class LateDataPort(RacyPort):
    """A read already under way when Esc lands returns data instead of failing."""

    def read(self, n):
        self.reading.set()
        end = time.monotonic() + self.timeout
        while time.monotonic() < end:
            time.sleep(0.005)
        return b"$GPGGA,,,,,,0,00,,,M,,M,,*66\r\nOK\r\n"


@pytest.fixture
def late(setup, monkeypatch):
    md, m, _ = setup
    ser = LateDataPort()
    monkeypatch.setattr(ports, "open_port", lambda node, *a, **k: ser)
    return md, m, ser


def test_a_late_reply_is_not_written_to_the_closed_at_transcript(late, thread_errors):
    """Without waiting for the reader, its last line goes to a log Esc already closed."""
    md, m, ser = late
    porttools.at_terminal(md, m, Port("tty", "/dev/ttyFAKE", "04", role="AT"))
    _leave(md, ser)
    assert thread_errors == []


def test_a_late_sentence_is_not_written_to_the_closed_nmea_log(late, thread_errors):
    from diaggrok import nmea
    md, m, ser = late
    nmeaview.open_view(md, m, Port("tty", "/dev/ttyFAKE", "01", role="NMEA"), nmea)
    _leave(md, ser)
    assert thread_errors == []
