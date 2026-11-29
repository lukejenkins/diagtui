"""The qdb screen calls diagmunge.diagserv as a library: no subprocess, no stdout parsing.

A fake file server stands in for the modem behind the library's Transport seam
(``send`` / ``recv_diag_serv`` / ``recv_binding``), injected through ``opener``.
GUIDs and file bytes are made up.
"""
from __future__ import annotations

import struct

import pytest

from diagmunge.diag_serv_cmd import parse_serv_request
from diagmunge.ports import Modem, Port

from diagtui import qdb
from diagtui.store import Session

GUID = bytes(range(0x40, 0x50))
# 25 READs of 4000 B, so an unthrottled screen would get 25 byte-count lines.
DATA = bytes(i & 0xFF for i in range(100_000))


def _hdr(rt: int, n: int) -> bytearray:
    b = bytearray(n)
    b[0:4] = bytes([0x80, 0x12, 0x16, 0x08])
    struct.pack_into("<HH", b, 12, 1, rt)
    return b


class FakeServer:
    def __init__(self, files=None, *, silent=False, empty=False):
        self.files = dict(files if files is not None else {GUID: DATA})
        self.silent, self.empty = silent, empty
        self.queue: list[bytes] = []
        self.closed = False

    def send(self, payload: bytes) -> None:
        if self.silent:
            return
        r = parse_serv_request(payload)
        if r.record_type == 0:
            b = _hdr(0, 18 + 20 * len(self.files))
            struct.pack_into(">H", b, 16, len(self.files))
            for i, (g, d) in enumerate(self.files.items()):
                b[18 + 20 * i:34 + 20 * i] = g
                struct.pack_into("<I", b, 34 + 20 * i, len(d))
        elif r.record_type == 1:
            b = _hdr(1, 35)
            b[16:32] = r.guid
            b[32] = 4
            self._guid = r.guid
        elif r.record_type == 2:
            chunk = b"" if self.empty else self.files[self._guid][r.offset:r.offset + r.length]
            b = _hdr(2, 27)
            struct.pack_into("<HHH", b, 10, 0, 1, 2)
            struct.pack_into("<H", b, 16, 4)
            struct.pack_into("<I", b, 18, r.offset)
            struct.pack_into("<H", b, 22, len(chunk))
            b = b + chunk
        else:
            b = _hdr(3, 19)
        self.queue.append(bytes(b))

    def recv_diag_serv(self, timeout):
        return self.queue.pop(0) if self.queue else None

    def recv_binding(self, timeout):
        return None

    def close(self):
        self.closed = True


def _modem() -> Modem:
    return Modem(key="usb:1-1", bus="USB", vendor="Test", product="fake",
                 ports=[Port("tty", "/dev/null", "02", role="DIAG")])


def test_pull_all_writes_the_file_and_records_it(tmp_path):
    server = FakeServer()
    lines: list[str] = []
    s = Session(tmp_path)
    rc = qdb.pull_all(_modem(), s, on_line=lines.append, opener=lambda m: server)
    assert rc == 0 and server.closed
    meta = s.meta()["qdb"]
    assert meta["rc"] == 0 and len(meta["files"]) == 1
    got = tmp_path / meta["files"][0]
    assert got.read_bytes() == DATA and got.suffix == ".qdb"
    assert meta["served"] == [{"guid": "43424140-4544-4746-4849-4a4b4c4d4e4f", "size": len(DATA)}]
    # Progress is throttled to tens of percent, not one line per 4000-byte READ.
    pct = [ln for ln in lines if ln.strip().endswith("bytes)")]
    assert 1 <= len(pct) <= 11
    assert any(ln.startswith("✓") for ln in lines)


def test_a_modem_without_a_file_server_says_so(tmp_path):
    lines: list[str] = []
    s = Session(tmp_path)
    rc = qdb.pull_all(_modem(), s, on_line=lines.append,
                      opener=lambda m: FakeServer(silent=True))
    assert rc == qdb.NO_FILE_SERVER
    assert lines == ["This modem does not serve files over DIAG (it has no qdb server)."]
    assert s.meta()["qdb"]["files"] == []


def test_a_named_but_empty_file_is_reported_not_written(tmp_path):
    lines: list[str] = []
    s = Session(tmp_path)
    rc = qdb.pull_all(_modem(), s, on_line=lines.append,
                      opener=lambda m: FakeServer(empty=True))
    assert rc == 1
    meta = s.meta()["qdb"]
    assert meta["files"] == [] and "0 bytes" in meta["served"][0]["error"]
    assert any(ln.startswith("✗") for ln in lines)


def test_list_files_names_each_file(tmp_path):
    lines: list[str] = []
    rc = qdb.list_files(_modem(), on_line=lines.append, opener=lambda m: FakeServer())
    assert rc == 0
    assert lines[0] == "The modem serves 1 file(s):"
    assert "43424140-4544-4746-4849-4a4b4c4d4e4f" in lines[1] and "100,000 bytes" in lines[1]


def test_a_port_that_will_not_open_is_one_line(tmp_path):
    def boom(m):
        raise OSError(16, "Device or resource busy")
    lines: list[str] = []
    assert qdb.list_files(_modem(), on_line=lines.append, opener=boom) == 1
    assert lines == ["✗ could not open the DIAG port: [Errno 16] Device or resource busy"]


def test_a_modem_with_no_diag_port_is_refused():
    m = Modem(key="usb:1-2", bus="USB", vendor="Test", product="fake", ports=[])
    with pytest.raises(qdb.QdbError):
        qdb.open_client(m)


def test_the_module_does_not_shell_out():
    import inspect
    src = inspect.getsource(qdb)
    assert "subprocess" not in src and "diag_serv_pull" not in src
