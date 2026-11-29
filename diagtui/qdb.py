"""Download the files a modem serves over DIAG (its qdb: the F3 message database).

Calls :mod:`diagmunge.diagserv`: ``list_files`` to see what the modem offers,
``pull_all`` to download every file into ``<session>/qdb/``. Only whole files are
written. The screen gets plain-language lines through ``on_line``.
"""
from __future__ import annotations

from diagmunge import DiagClient
from diagmunge.diagserv import SERV_GUARD, NoFileServer, PullError
from diagmunge.diagserv import list_files as _list_files
from diagmunge.diagserv import pull_all as _pull_all
from diagmunge.ports import Modem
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


def _with_client(m: Modem, on_line, opener, fn) -> int:
    try:
        client = opener(m)
    except (OSError, QdbError) as exc:
        on_line(f"✗ could not open the DIAG port: {exc}")
        return 1
    try:
        return fn(client)
    except NoFileServer:
        on_line("This modem does not serve files over DIAG (it has no qdb server).")
        return NO_FILE_SERVER
    except PullError as exc:
        on_line(f"✗ {exc}")
        return 1
    finally:
        client.close()


def list_files(m: Modem, on_line=print, opener=open_client) -> int:
    def run(client) -> int:
        listing = _list_files(client)
        on_line(f"The modem serves {len(listing.files)} file(s):")
        for f in listing.files:
            note = "" if f.size else "  (empty: the firmware names this file but does not carry it)"
            on_line(f"  {f.guid_file}  {f.size:,} bytes{note}")
        return 0
    return _with_client(m, on_line, opener, run)


class _Throttle:
    """Pass on every result line, but a byte count only every 10 %."""

    def __init__(self, on_line) -> None:
        self.on_line = on_line
        self.shown = -1

    def __call__(self, done: int, total, line: str) -> None:
        if not line[:1].isdigit():
            self.on_line(line)
            if line.startswith(("✓", "✗")):
                self.shown = -1
            return
        if not total:
            return
        tenth = done * 10 // total
        if tenth > self.shown:
            self.shown = tenth
            self.on_line(f"  {done * 100 // total}%  ({done:,} of {total:,} bytes)")


def pull_all(m: Modem, s: Session, on_line=print, opener=open_client) -> int:
    out = s.folder / "qdb"
    served: list[dict] = []

    def run(client) -> int:
        items = _pull_all(client, out, on_progress=_Throttle(on_line))
        served.extend({"guid": i.file.guid_file, "size": i.file.size,
                       **({"error": i.error} if i.error else {})} for i in items)
        if not items:
            on_line("The modem lists no files.")
            return 1
        return 0 if all(i.path for i in items) else 1

    rc = _with_client(m, on_line, opener, run)
    files = sorted(p for p in out.rglob("*") if p.is_file()) if out.is_dir() else []
    s.update(qdb={"rc": rc, "files": [str(p.relative_to(s.folder)) for p in files],
                  "served": served})
    return rc
