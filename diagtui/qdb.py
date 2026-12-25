"""Download the files a modem serves over DIAG (its qdb: the F3 message database).

Calls :mod:`diagmunge.diagserv`: ``list_files`` to see what the modem offers,
``pull_all`` to download every file into the ``qdb/`` folder of the modem's
firmware build (:func:`diagtui.store.qdb_dir`): one copy per build, shared by
every unit on it, with a note beside each file of which unit it came from and
when. Only whole files are written. The screen gets plain-language lines
through ``on_line``: progress as bytes of the announced size, and the file
server's own lines put in plain words (:func:`plain`). ``on_raw`` gets the line
as the file server library wrote it, whenever that differs, so a log can keep
both.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from diagmunge import DiagClient
from diagmunge.diagserv import SERV_GUARD, NoFileServer, PullError
from diagmunge.diagserv import list_files as _list_files
from diagmunge.diagserv import pull_all as _pull_all
from diagmunge.ports import Modem
from diagtui import store
from diagtui.store import Session

#: Exit codes the screen shows: 0 done, 1 failed, 2 no file server on this modem.
NO_FILE_SERVER = 2


class QdbError(Exception):
    pass


def _port(m: Modem) -> str:
    p = m.role("DIAG")
    if p is None:
        raise QdbError("this modem has no DIAG port that answered")
    return p.node


def open_client(m: Modem) -> DiagClient:
    """The modem's DIAG port, with the guard that allows only file requests."""
    return DiagClient.from_serial(_port(m), open_retries=5, guard=SERV_GUARD)


def _size(n: int, of: int | None = None) -> str:
    """``n`` bytes in MB, or in kB when ``of`` (default ``n``) is under 1 MB."""
    return f"{n / 1e6:.1f} MB" if (n if of is None else of) >= 1e6 else f"{n / 1e3:.1f} kB"


def _short(guid: str) -> str:
    """A file's name as the qdb page shows it."""
    return f"qdb {guid[:8]}…"


def _arrived(got: int, size: int) -> str:
    """What came of a file that is not whole. Exact bytes when the rounded sizes
    would read the same, or when it is not a shortfall at all."""
    if got >= size:
        return f"{got:,} bytes arrived where the modem announced {size:,}"
    if _size(got, size) == _size(size):
        return f"{size - got:,} bytes short of {_size(size)}"
    return f"only {_size(got, size)} of {_size(size)} arrived"


#: What the file server library's lines mean, for someone who knows modems but
#: not this code. The first match wins; a line with no entry is shown as it came.
_PLAIN = [(re.compile(pat), say) for pat, say in (
    (r"FILE_LIST: (\d+) file\(s\); pulling (\S+) \((\d+) B\)",
     lambda n, g, b: f"The modem offers {n} file(s); downloading {_short(g)} "
                     f"({_size(int(b)) if int(b) else 'size not given'})"),
    (r"READ at \d+ timed out; retry (\d+)/(\d+)",
     lambda k, n: f"The modem did not answer in time; asking again (try {k} of {n})"),
    (r"✓ (\S+)\.qdb", lambda g: f"✓ {_short(g)}: every byte arrived; saved"),
    (r"✗ (\S+): incomplete: held (\d+) of 0 B; not written",
     lambda g, a: f"✗ {_short(g)}: the modem did not say how big this file is, so the "
                  f"{_size(int(a))} that arrived could not be checked; not saved"),
    (r"✗ (\S+): incomplete: held (\d+) of (\d+) B; not written",
     lambda g, a, b: f"✗ {_short(g)}: {_arrived(int(a), int(b))}; not saved"),
    (r"✗ (\S+): .*(?:serves 0 bytes of it|will not serve it)",
     lambda g: f"✗ {_short(g)}: the modem names this file but does not carry it"),
    (r"✗ (\S+): (?:no DIAG_SERV READ data at|READ at) offset 0x0 ",
     lambda g: f"✗ {_short(g)}: the modem opened the file but sent none of it; not saved"),
    (r"✗ (\S+): (?:no DIAG_SERV READ data at|READ at) offset 0x([0-9a-f]+) ",
     lambda g, at: f"✗ {_short(g)}: the modem stopped sending {_size(int(at, 16))} in; "
                   "not saved"),
    (r"✗ (\S+): no DIAG_SERV response to ",
     lambda g: f"✗ {_short(g)}: the modem stopped answering; not saved"),
    (r"✗ (\S+): (?:open|OPEN) refused",
     lambda g: f"✗ {_short(g)}: the modem would not open this file"),
    (r"✗ (\S+): CLOSE refused",
     lambda g: f"✗ {_short(g)}: the modem did not close the file cleanly; not saved"),
    (r"the modem announces no files", lambda: "The modem lists no files."),
)]


def plain(line: str) -> str:
    """``line`` from the file server library in plain words."""
    for pat, say in _PLAIN:
        hit = pat.match(line)
        if hit:
            return say(*hit.groups())
    return line


def _tell(line: str, on_line, on_raw=None) -> None:
    """Show ``line`` in plain words; pass the raw line on when the two differ."""
    said = plain(line)
    on_line(said)
    if on_raw is not None and said != line:
        on_raw(line)


def _with_client(m: Modem, on_line, opener, fn, on_raw=None) -> int:
    try:
        client = opener(m)
    except (OSError, QdbError) as exc:
        on_line(f"✗ could not open the DIAG port: {exc}")
        return 1
    try:
        return fn(client)
    except NoFileServer as exc:
        on_line("This modem does not serve files over DIAG (it has no qdb server).")
        if on_raw is not None:
            on_raw(str(exc))
        return NO_FILE_SERVER
    except PullError as exc:
        on_line(f"✗ {exc}")
        return 1
    finally:
        client.close()


def list_files(m: Modem, on_line=print, opener=open_client, on_raw=None) -> int:
    def run(client) -> int:
        listing = _list_files(client)
        on_line(f"The modem serves {len(listing.files)} file(s):")
        for f in listing.files:
            note = "" if f.size else "  (empty: the firmware names this file but does not carry it)"
            on_line(f"  {f.guid_file}  {f.size:,} bytes{note}")
        return 0
    return _with_client(m, on_line, opener, run, on_raw)


#: With no announced size there is no percentage: one line per this many bytes.
SO_FAR_STEP = 500_000


class _Throttle:
    """Pass on every result line in plain words, but a byte count only every
    10 % of the announced size: ``qdb 43424140…  2.0 MB of ~6.7 MB, 30%``. A
    file whose size the modem does not give gets ``2.0 MB so far`` instead."""

    def __init__(self, on_line, on_raw=None) -> None:
        self.on_line, self.on_raw = on_line, on_raw
        self.name, self.shown = "", -1

    def __call__(self, done: int, total, line: str) -> None:
        if not line[:1].isdigit():
            hit = re.match(r"FILE_LIST: .* pulling (\S+)", line)
            if hit:
                self.name = _short(hit.group(1)) + "  "
            _tell(line, self.on_line, self.on_raw)
            if line.startswith(("✓", "✗")):
                self.shown = -1
            return
        step = done * 10 // total if total else done // SO_FAR_STEP
        if step > self.shown:
            self.shown = step
            self.on_line(self.name + (f"{_size(done, total)} of ~{_size(total)}, "
                                      f"{done * 100 // total}%" if total
                                      else f"{_size(done)} so far"))


def pull_all(m: Modem, s: Session, on_line=print, opener=open_client, on_raw=None) -> int:
    """Download every file the modem serves into its firmware build's shared
    folder. The session records the pull; its ``files`` are the files this pull
    saved, as paths from the session folder."""
    out = store.qdb_dir(m)
    served: list[dict] = []
    saved: list[Path] = []

    def run(client) -> int:
        items = _pull_all(client, out, on_progress=_Throttle(on_line, on_raw))
        served.extend({"guid": i.file.guid_file, "size": i.file.size,
                       **({"error": i.error} if i.error else {})} for i in items)
        saved.extend(Path(i.path) for i in items if i.path)
        return 0 if items and all(i.path for i in items) else 1   # no files: the library said so

    rc = _with_client(m, on_line, opener, run, on_raw)
    for p in saved:
        store.mark_qdb(p, store.unit_tag(m), m.firmware)
    s.update(qdb={"rc": rc, "files": [os.path.relpath(p, s.folder) for p in sorted(saved)],
                  "served": served})
    return rc
