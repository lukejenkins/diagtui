"""The qdb screen calls diagmunge.diagserv as a library: no subprocess, no stdout parsing.

A fake file server stands in for the modem behind the library's Transport seam
(``send`` / ``recv_diag_serv`` / ``recv_binding``), injected through ``opener``.
GUIDs and file bytes are made up.
"""
from __future__ import annotations

import re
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
    def __init__(self, files=None, *, silent=False, empty=False, sizeless=False, drop_reads=0,
                 refuse=()):
        self.files = dict(files if files is not None else {GUID: DATA})
        self.silent, self.empty = silent, empty
        self.refuse = refuse    # record types answered with a DIAG error reply (bad command)
        # sizeless: FILE_LIST says 0 bytes, so the size is not known until the end
        self.sizeless, self.drop_reads = sizeless, drop_reads
        self.queue: list[bytes] = []
        self.closed = False

    def send(self, payload: bytes) -> None:
        if self.silent:
            return
        r = parse_serv_request(payload)
        if r.record_type in self.refuse:
            self.queue.append(b"\x13" + bytes(payload))
            return
        if r.record_type == 0:
            b = _hdr(0, 18 + 20 * len(self.files))
            struct.pack_into(">H", b, 16, len(self.files))
            for i, (g, d) in enumerate(self.files.items()):
                b[18 + 20 * i:34 + 20 * i] = g
                struct.pack_into("<I", b, 34 + 20 * i, 0 if self.sizeless else len(d))
        elif r.record_type == 1:
            b = _hdr(1, 35)
            b[16:32] = r.guid
            b[32] = 4
            self._guid = r.guid
        elif r.record_type == 2:
            if self.drop_reads:              # an unanswered READ: the caller asks again
                self.drop_reads -= 1
                return
            data = self.files[self._guid]
            chunk = b"" if self.empty else data[r.offset:r.offset + r.length]
            more = 0x8000 if r.offset + len(chunk) < len(data) else 0   # the more-data flag
            b = _hdr(2, 27)
            struct.pack_into("<HHH", b, 10, more, 1, 2)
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
    pct = [ln for ln in lines if ln.endswith("%")]
    assert 1 <= len(pct) <= 11
    assert any(ln.startswith("✓") for ln in lines)


# ── progress a person can read ───────────────────────────────────────

SHORT = "qdb 43424140…"          # how the qdb page names this file


def _pull(tmp_path, server):
    lines: list[str] = []
    raw: list[str] = []
    rc = qdb.pull_all(_modem(), Session(tmp_path), on_line=lines.append,
                      opener=lambda m: server, on_raw=raw.append)
    return rc, lines, raw


def test_progress_is_bytes_of_the_expected_size_with_a_percentage(tmp_path):
    _rc, lines, _raw = _pull(tmp_path, FakeServer())
    pct = [ln for ln in lines if ln.endswith("%")]
    for ln in pct:
        assert re.fullmatch(rf"{SHORT}  \d+\.\d kB of ~100\.0 kB, \d+%", ln), ln
    assert pct[-1] == f"{SHORT}  100.0 kB of ~100.0 kB, 100%"
    got = [int(ln.rsplit(" ", 1)[1][:-1]) for ln in pct]
    assert got == sorted(got) and got[0] < 20           # it starts early and only grows


def test_a_big_file_is_counted_in_mb(tmp_path):
    _rc, lines, _raw = _pull(tmp_path, FakeServer({GUID: bytes(2_100_000)}))
    assert f"{SHORT}  2.1 MB of ~2.1 MB, 100%" in lines
    assert f"{SHORT}  0.2 MB of ~2.1 MB, 10%" in lines          # both in the total's unit
    assert len([ln for ln in lines if ln.endswith("%")]) <= 11  # 525 READs, 11 lines
    assert "The modem offers 1 file(s); downloading qdb 43424140… (2.1 MB)" in lines


def test_each_file_is_named_in_its_own_progress_lines(tmp_path):
    other = bytes(range(0x60, 0x70))
    rc, lines, _raw = _pull(tmp_path, FakeServer({GUID: DATA, other: DATA[:50_000]}))
    assert rc == 0
    assert f"{SHORT}  100.0 kB of ~100.0 kB, 100%" in lines
    assert "qdb 63626160…  4.0 kB of ~50.0 kB, 8%" in lines     # the count starts again
    assert "qdb 63626160…  50.0 kB of ~50.0 kB, 100%" in lines


def test_the_screen_gets_plain_words_and_the_log_gets_the_raw_line(tmp_path):
    rc, lines, raw = _pull(tmp_path, FakeServer(drop_reads=1))
    assert rc == 0
    assert lines[0] == "The modem offers 1 file(s); downloading qdb 43424140… (100.0 kB)"
    assert "The modem did not answer in time; asking again (try 1 of 4)" in lines
    assert lines[-1] == "✓ qdb 43424140…: every byte arrived; saved"
    assert not any("FILE_LIST" in ln or "READ at" in ln or " B)" in ln for ln in lines)
    assert raw == [
        "FILE_LIST: 1 file(s); pulling 43424140-4544-4746-4849-4a4b4c4d4e4f (100000 B)",
        "READ at 0 timed out; retry 1/4",
        "✓ 43424140-4544-4746-4849-4a4b4c4d4e4f.qdb"]      # and no line per READ


def test_an_unknown_size_shows_bytes_so_far_and_no_percentage(tmp_path):
    rc, lines, raw = _pull(tmp_path, FakeServer({GUID: bytes(1_200_000)}, sizeless=True))
    assert "The modem offers 1 file(s); downloading qdb 43424140… (size not given)" in lines
    so_far = [ln for ln in lines if ln.endswith("so far")]
    assert so_far[0] == f"{SHORT}  4.0 kB so far" and so_far[-1] == f"{SHORT}  1.0 MB so far"
    assert 2 <= len(so_far) <= 4                        # one per half megabyte, not per READ
    assert not any("%" in ln for ln in lines)
    # With no size to check the bytes against, the file is not saved: say that plainly.
    assert rc == 1
    assert lines[-1] == (f"✗ {SHORT}: the modem did not say how big this file is, so the "
                         "1.2 MB that arrived could not be checked; not saved")
    assert raw[-1].endswith("incomplete: held 1200000 of 0 B; not written")


def test_a_modem_that_never_answers_the_first_read_sent_nothing(tmp_path):
    rc, lines, raw = _pull(tmp_path, FakeServer(drop_reads=5))
    assert rc == 1
    assert lines[-5:-1] == [f"The modem did not answer in time; asking again (try {k} of 4)"
                            for k in (1, 2, 3, 4)]
    assert lines[-1] == f"✗ {SHORT}: the modem opened the file but sent none of it; not saved"
    assert raw[-1].endswith("READ data at offset 0x0 within 3.0s after 4 retries")


def test_a_refused_open_is_said_in_plain_words(tmp_path):
    rc, lines, raw = _pull(tmp_path, FakeServer(refuse=(1,)))
    assert rc == 1
    assert lines[-1] == f"✗ {SHORT}: the modem would not open this file"
    assert "OPEN refused by the modem" in raw[-1]


def test_a_refused_first_read_means_the_modem_does_not_carry_the_file(tmp_path):
    rc, lines, raw = _pull(tmp_path, FakeServer(refuse=(2,)))
    assert rc == 1
    assert lines[-1] == f"✗ {SHORT}: the modem names this file but does not carry it"
    assert "will not serve it" in raw[-1]


def test_a_refused_close_is_said_in_plain_words(tmp_path):
    rc, lines, raw = _pull(tmp_path, FakeServer(refuse=(3,)))
    assert rc == 1
    assert lines[-1] == f"✗ {SHORT}: the modem did not close the file cleanly; not saved"
    assert "CLOSE refused by the modem" in raw[-1]


def test_an_empty_file_list_is_one_plain_line_with_the_raw_line_after_it(tmp_path, monkeypatch):
    def nothing(client, out, on_progress):          # what the library does for an empty list
        on_progress(0, None, "the modem announces no files")
        return []
    monkeypatch.setattr(qdb, "_pull_all", nothing)
    seen: list[str] = []
    rc = qdb.pull_all(_modem(), Session(tmp_path), on_line=seen.append,
                      opener=lambda m: FakeServer(), on_raw=lambda x: seen.append(f"raw: {x}"))
    assert rc == 1
    assert seen == ["The modem lists no files.", "raw: the modem announces no files"]


def test_a_line_with_no_plain_version_is_shown_once_as_it_came():
    lines: list[str] = []
    raw: list[str] = []
    line = "✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: unparseable DIAG_SERV READ response: 00"
    qdb._Throttle(lines.append, raw.append)(0, None, line)
    assert lines == [line] and raw == []                # no second copy as a raw line


@pytest.mark.parametrize("raw, said", [
    ("READ at 8000 timed out; retry 3/4",
     "The modem did not answer in time; asking again (try 3 of 4)"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: incomplete: held 2100000 of 6700000 B; "
     "not written", f"✗ {SHORT}: only 2.1 MB of 6.7 MB arrived; not saved"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: no DIAG_SERV READ data at offset 0x200b20 "
     "within 3.0s after 4 retries", f"✗ {SHORT}: the modem stopped sending 2.1 MB in; "
                                    "not saved"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: READ at offset 0x200b20 returned zero bytes; "
     "stalled", f"✗ {SHORT}: the modem stopped sending 2.1 MB in; not saved"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: no DIAG_SERV response to OPEN within 3.0s",
     f"✗ {SHORT}: the modem stopped answering; not saved"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: open refused (record_type=1, handle=None): "
     "the modem does not hold this file", f"✗ {SHORT}: the modem would not open this file"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: OPEN refused by the modem (bad command, 0x13)",
     f"✗ {SHORT}: the modem would not open this file"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: OPEN refused (bad command, 0x13), but the "
     "reply echoes another request", f"✗ {SHORT}: the modem would not open this file"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: CLOSE refused by the modem (bad command, 0x13)",
     f"✗ {SHORT}: the modem did not close the file cleanly; not saved"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: READ at offset 0 refused by the modem "
     "(bad command, 0x13): it announces 43424140-4544-4746-4849-4a4b4c4d4e4f (size 100000) "
     "but will not serve it; this firmware does not carry the file",
     f"✗ {SHORT}: the modem names this file but does not carry it"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: READ at offset 0x200b20 refused by the modem "
     "(bad command, 0x13)", f"✗ {SHORT}: the modem stopped sending 2.1 MB in; not saved"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: no DIAG_SERV READ data at offset 0x0 within "
     "3.0s after 4 retries",
     f"✗ {SHORT}: the modem opened the file but sent none of it; not saved"),
    # A shortfall too small to show in MB is given in bytes, not as "6.7 MB of 6.7 MB".
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: incomplete: held 6699000 of 6700000 B; "
     "not written", f"✗ {SHORT}: 1,000 bytes short of 6.7 MB; not saved"),
    ("✗ 43424140-4544-4746-4849-4a4b4c4d4e4f: incomplete: held 6700000 of 6700000 B; "
     "not written", f"✗ {SHORT}: 6,700,000 bytes arrived where the modem announced 6,700,000; "
                    "not saved"),
    ("the modem announces no files", "The modem lists no files."),
    ("a line nobody has translated yet", "a line nobody has translated yet"),
])
def test_known_file_server_lines_have_plain_versions(raw, said):
    assert qdb.plain(raw) == said


def test_the_qdb_job_shows_plain_lines_and_logs_the_raw_ones_too(tmp_path, monkeypatch):
    from diagtui import store, ui
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    m = _modem()
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=False)
    md.rescan()
    pull, shown = qdb.pull_all, []

    def fake_modem(m_, s, on_line, **kw):
        def line(x):
            on_line(x)
            shown.append(md.jobs[m.key].last)           # what the status line reads
        return pull(m_, s, on_line=line, opener=lambda m: FakeServer(), **kw)
    monkeypatch.setattr(qdb, "pull_all", fake_modem)
    ui.cmd_qdb(md, m)
    assert md.jobs[m.key].done.startswith("qdb downloaded")
    assert shown[0].startswith("The modem offers 1 file(s)") and shown[-1].startswith("✓ qdb ")
    assert any(re.search(r"kB of ~100\.0 kB, \d+%$", x) for x in shown)
    assert not any("FILE_LIST" in x for x in shown)
    # The raw line is logged last; the status line must still hold the plain one.
    assert md.jobs[m.key].last == "✓ qdb 43424140…: every byte arrived; saved"
    log = [ln.split("  ", 1)[1] for ln in store.find_session(m).activity_lines()]
    at = log.index("The modem offers 1 file(s); downloading qdb 43424140… (100.0 kB)")
    assert log[at + 1] == ("  raw: FILE_LIST: 1 file(s); pulling "
                           "43424140-4544-4746-4849-4a4b4c4d4e4f (100000 B)")
    assert "  raw: ✓ 43424140-4544-4746-4849-4a4b4c4d4e4f.qdb" in log
    assert [ln for ln in log if "FILE_LIST" in ln] == [log[at + 1]]


def test_listing_logs_why_there_is_no_file_server(tmp_path, monkeypatch):
    from diagtui import store, ui
    monkeypatch.setenv("DIAGTUI_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    m = _modem()
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=False)
    md.rescan()
    ls = qdb.list_files
    monkeypatch.setattr(qdb, "list_files", lambda m_, **kw: ls(
        m_, opener=lambda m: FakeServer(silent=True), **kw))
    ui.cmd_qdb_list(md, m)
    said = "This modem does not serve files over DIAG (it has no qdb server)."
    assert md.jobs[m.key].last == said
    log = [ln.split("  ", 1)[1] for ln in store.find_session(m).activity_lines()]
    at = log.index(said)
    assert log[at + 1].startswith("  raw: ") and "FILE_LIST" in log[at + 1]


def test_a_modem_without_a_file_server_says_so(tmp_path):
    lines: list[str] = []
    s = Session(tmp_path)
    rc = qdb.pull_all(_modem(), s, on_line=lines.append,
                      opener=lambda m: FakeServer(silent=True))
    assert rc == qdb.NO_FILE_SERVER
    assert lines == ["This modem does not serve files over DIAG (it has no qdb server)."]
    assert s.meta()["qdb"]["files"] == []


def test_why_there_is_no_file_server_goes_to_the_log(tmp_path):
    lines: list[str] = []
    raw: list[str] = []
    rc = qdb.list_files(_modem(), on_line=lines.append, on_raw=raw.append,
                        opener=lambda m: FakeServer(silent=True))
    assert rc == qdb.NO_FILE_SERVER
    assert lines == ["This modem does not serve files over DIAG (it has no qdb server)."]
    assert len(raw) == 1 and "FILE_LIST" in raw[0]


def test_a_download_logs_why_there_is_no_file_server_too(tmp_path):
    rc, lines, raw = _pull(tmp_path, FakeServer(silent=True))
    assert rc == qdb.NO_FILE_SERVER
    assert lines == ["This modem does not serve files over DIAG (it has no qdb server)."]
    assert len(raw) == 1 and "FILE_LIST" in raw[0]


def test_a_named_but_empty_file_is_reported_not_written(tmp_path):
    lines: list[str] = []
    s = Session(tmp_path)
    rc = qdb.pull_all(_modem(), s, on_line=lines.append,
                      opener=lambda m: FakeServer(empty=True))
    assert rc == 1
    meta = s.meta()["qdb"]
    assert meta["files"] == [] and "0 bytes" in meta["served"][0]["error"]
    assert any(ln.startswith("✗") for ln in lines)
    assert lines[-1] == "✗ qdb 43424140…: the modem names this file but does not carry it"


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
