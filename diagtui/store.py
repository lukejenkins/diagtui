"""Where diagtui keeps what it collects: by vendor, model, firmware build and unit.

    $DIAGTUI_HOME (default ~/diagtui)/
      <Vendor>/<Model>/<Firmware>/       the firmware the modem reports (AT+CGMR)
        qdb/                             files pulled from the modem's DIAG file server,
          <guid>.qdb                     one copy per firmware build, shared by every
          <guid>.qdb.json                unit on it; the .json says which unit, and when
        <serial or IMEI>/                one folder per physical modem
          <YYYYmmdd-HHMMSS>/             a session: everything from one sitting
            session.json                 modem identity, ports, what was run
            info.json                    identity + SIM read over AT
            notes.jsonl                  timestamped notes the user added
            diag-<time>.hdlc             raw DIAG log captures (diaggulp)

A firmware update starts a new ``<Firmware>`` branch by itself. A modem whose
firmware is not known is filed under ``unknown-firmware``, and its qdb is kept
in its own unit folder there: nothing says two such units run the same build.

Earlier builds kept ``<Vendor>_<Model>_<serial or IMEI>/<date-time>/`` with the
qdb inside each session; :func:`migrate` moves those folders here.
"""
from __future__ import annotations

import filecmp
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from diagmunge.ports import Modem, clean_model, placeholder_serial

#: The ``<Firmware>`` folder of a modem that did not say what it runs.
UNKNOWN_FW = "unknown-firmware"
_STAMP = re.compile(r"\d{8}-\d{6}")           # a session folder's name


def home() -> Path:
    return Path(os.environ.get("DIAGTUI_HOME") or Path.home() / "diagtui")


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "-", s or "").strip("-") or "unknown"


def _part(s: str, empty: str = "unknown") -> str:
    """One folder name from what a modem reported: never empty, ``.`` or ``..``."""
    return re.sub(r"[^A-Za-z0-9.-]+", "-", str(s or "")).strip("-.") or empty


def _tag(m: Modem) -> str:
    return (m.serial if not placeholder_serial(m.serial) else "") or m.imei \
        or m.key.replace(":", "-")


def unit_tag(m: Modem) -> str:
    """A physical modem's own name: the USB serial, or the IMEI when the serial is a
    factory placeholder shared by every unit (SIMCom ships 0123456789ABCDEF)."""
    return _part(_tag(m))


def _unit_dir(vendor: str, model: str, firmware: str, unit: str) -> Path:
    return home() / _part(vendor) / _part(model) / _part(firmware, UNKNOWN_FW) / _part(unit)


def _qdb_dir(unit_dir: Path) -> Path:
    fw = unit_dir.parent
    return (unit_dir if fw.name == UNKNOWN_FW else fw) / "qdb"


def modem_dir(m: Modem) -> Path:
    """One folder per physical modem, in the branch of the firmware it runs now."""
    return _unit_dir(m.vendor, m.short_model or m.product, m.firmware, _tag(m))


def firmware_dir(m: Modem) -> Path:
    return modem_dir(m).parent


def qdb_dir(m: Modem) -> Path:
    """Where the qdb of this modem's firmware build is kept: one copy, shared by
    every unit on that build. With the firmware not known, nothing says two units
    run the same build, so each keeps its own."""
    return _qdb_dir(modem_dir(m))


def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=str) + "\n")
    tmp.replace(path)


@dataclass
class Session:
    folder: Path

    @property
    def meta_path(self) -> Path:
        return self.folder / "session.json"

    def meta(self) -> dict:
        try:
            return json.loads(self.meta_path.read_text())
        except (OSError, ValueError):
            return {}

    def update(self, **kw) -> dict:
        d = self.meta()
        d.update(kw)
        write_json(self.meta_path, d)
        return d

    def note(self, text: str) -> dict:
        rec = {"t": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
               "t_ns": time.time_ns(), "text": text}
        with open(self.folder / "notes.jsonl", "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        return rec

    def notes(self) -> list[dict]:
        try:
            return [json.loads(x) for x in (self.folder / "notes.jsonl").read_text().splitlines()
                    if x.strip()]
        except OSError:
            return []

    def activity(self, text: str) -> None:
        """Append one line to the session's activity.log (what diagtui did, and when)."""
        with open(self.folder / "activity.log", "a") as fh:
            fh.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {text}\n")

    def activity_lines(self) -> list[str]:
        try:
            return (self.folder / "activity.log").read_text().splitlines()
        except OSError:
            return []

    def files(self) -> list[Path]:
        return sorted(p for p in self.folder.rglob("*") if p.is_file()
                      and not p.name.endswith((".tmp", ".pid")))


def legacy_dirs(m: Modem) -> list[Path]:
    """The flat folders earlier builds used for this modem. :func:`migrate` leaves a
    session there while its capture runs, so it is still found, shown and stoppable."""
    old = m.serial or (m.imei[-6:] if m.imei else "") or m.key.replace(":", "-")
    names = (f"{_safe(m.vendor)}_{_safe(m.short_model or m.product)}_{_safe(_tag(m))}",
             f"{_safe(m.vendor)}_{_safe(m.model or m.product)}_{_safe(old)}")
    return [home() / n for n in dict.fromkeys(names)]


def unit_dirs(m: Modem) -> list[Path]:
    """Every folder that can hold this unit's sessions: its folder in the current
    firmware branch first, then in the other branches, then the flat ones."""
    here = modem_dir(m)
    try:
        others = sorted(d for fw in here.parent.parent.iterdir()
                        if (d := fw / here.name) != here and d.is_dir())
    except OSError:
        others = []
    return [here, *others, *legacy_dirs(m)]


def _sessions(d: Path, day: str = "") -> list[Path]:
    """The session folders in ``d``, oldest first (with ``day``, that day's only)."""
    try:
        return sorted((p for p in d.iterdir() if _STAMP.fullmatch(p.name)
                       and p.name.startswith(day) and p.is_dir()), key=lambda p: p.name)
    except OSError:
        return []


def _capturing(folder: Path) -> bool:
    """Is a capture that was started in this session folder still running?"""
    from diagtui import logging_            # it imports this module
    cur = logging_.current(Session(folder))
    return bool(cur and logging_.alive(cur.get("pid")))


def _ended_today(folder: Path, day: str) -> bool:
    """Did this session's capture end on ``day``: by a Stop, else by its last data?"""
    from diagtui import logging_
    rec = logging_.current(Session(folder)) or {}
    try:
        at = rec.get("stopped_at") or rec.get("stopping_at")
        t = (datetime.fromisoformat(at).astimezone() if at
             else datetime.fromtimestamp(os.stat(rec["file"]).st_mtime))
    except (KeyError, OSError, TypeError, ValueError):
        return False
    return t.strftime("%Y%m%d") == day


def find_session(m: Modem) -> Session | None:
    """The session to show for ``m``, without creating anything: the one whose
    capture is still running, wherever it is (another firmware branch, a flat
    folder of an earlier build, yesterday). Else today's newest, or the one whose
    capture ended today (it ran past midnight: its check and report are still to
    do), in the current firmware branch or in a flat folder (a session not moved
    yet). With the firmware not known there is no current branch, so then in any
    of the unit's folders: one unanswered firmware read does not re-file a modem."""
    for d in unit_dirs(m):                  # a unit has one DIAG port: one capture
        last = _sessions(d)[-1:]
        if last and _capturing(last[0]):
            return Session(last[0])
    day = datetime.now().strftime("%Y%m%d")
    dirs = [modem_dir(m), *legacy_dirs(m)] if m.firmware else unit_dirs(m)
    found = [p for d in dirs for p in _sessions(d, day)] or [
        p for d in dirs for p in _sessions(d)[-1:] if _ended_today(p, day)]
    return Session(max(found, key=lambda p: p.name)) if found else None


def open_session(m: Modem) -> Session:
    """The session work on ``m`` goes into: :func:`find_session`'s, else a new one
    in the current firmware branch. So a firmware update starts a new branch."""
    s = find_session(m)
    if s is not None and s.folder.parent != modem_dir(m):
        return s                            # not in this branch: its record stands
    s = s or new_session(m)
    s.update(modem={"vendor": m.vendor, "model": m.model, "product": m.product,
                    "firmware": m.firmware, "imei": m.imei, "serial": m.serial,
                    "usb_id": m.vid_pid, "connection": m.bus},
             ports=[{"role": p.role, "node": p.node, "interface": p.interface,
                     "usb_class": p.usb_class, "driver": p.driver} for p in m.ports])
    return s


def history(m: Modem) -> list[tuple[Path, str]]:
    """Every session of this unit, newest first, each with the firmware branch it
    is in (``""`` for one still in a flat folder)."""
    flat = legacy_dirs(m)
    out = [(p, "" if d in flat else d.parent.name) for d in unit_dirs(m) for p in _sessions(d)]
    return sorted(out, key=lambda x: x[0].name, reverse=True)


def new_session(m: Modem) -> Session:
    d = modem_dir(m)
    d.mkdir(parents=True, exist_ok=True)
    s = Session(d / now_stamp())
    s.folder.mkdir()
    return s


# ── the qdb: one copy per firmware build ─────────────────────────────────────

def qdb_files(m: Modem) -> list[Path]:
    """The qdb files on file for this modem's firmware build, whichever unit pulled them."""
    return sorted(p for p in qdb_dir(m).glob("*.qdb") if p.is_file())


def mark_qdb(p: Path, unit: str, firmware: str, at: str | None = None) -> None:
    """Record beside the qdb file ``p`` which unit it was downloaded from, and when."""
    write_json(p.with_name(p.name + ".json"), {
        "unit": unit, "firmware": firmware,
        "at": at or datetime.now().isoformat(timespec="seconds")})


def qdb_source(p: Path) -> dict:
    """What :func:`mark_qdb` recorded for the qdb file ``p`` (``{}``: nothing)."""
    try:
        d = json.loads(p.with_name(p.name + ".json").read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


# ── moving an earlier build's flat folders into this layout ──────────────────

class _Stay(Exception):
    """Why a session is left where it is."""


class _Running(_Stay):
    """Its capture is still running."""


def _link_breaks(folder: Path) -> bool:
    """Would moving ``folder`` break a link in it: a relative one to something
    outside it, or one by full path to something inside it?"""
    folder = Path(os.path.abspath(folder))
    for top, dirs, files in os.walk(folder):            # links are not followed
        for p in (os.path.join(top, n) for n in dirs + files):
            if os.path.islink(p):
                to = os.readlink(p)
                inside = Path(os.path.normpath(os.path.join(top, to))).is_relative_to(folder)
                if os.path.isabs(to) == inside:
                    return True
    return False


def _linked(root: Path, d: Path) -> bool:
    """Is ``d``, or a folder between it and ``root``, a link? It could lead out of
    the home."""
    while d != root and d != d.parent:
        if d.is_symlink():
            return True
        d = d.parent
    return False


def _rehome(root: Path, flat: Path, old: Path, say) -> int:
    """Move one flat session into its firmware branch, its ``qdb/*.qdb`` into the
    firmware's shared folder first. Returns how many qdb files stayed with the
    session; raises :class:`_Stay` to leave the session where it is."""
    def rel(p: Path) -> str:
        return p.relative_to(root).as_posix()
    if old.is_symlink() or _link_breaks(old):
        raise _Stay("it is, or holds, a link that a move would break")
    if _capturing(old):
        raise _Running
    meta = Session(old).meta()
    md = meta.get("modem") if isinstance(meta, dict) else None
    md = md if isinstance(md, dict) else {}
    v, model, tag = flat.name.split("_")            # what the folder name itself says
    vendor, serial, fw = md.get("vendor") or v, md.get("serial") or "", md.get("firmware") or ""
    unit = _unit_dir(vendor, clean_model(vendor, md.get("model") or "") or md.get("product")
                     or model, fw, ("" if placeholder_serial(serial) else serial)
                     or md.get("imei") or tag)
    new, shared, kept = unit / old.name, _qdb_dir(unit), 0
    if _linked(root, unit):
        raise _Stay(f"a folder on the way to {rel(unit)} is a link")
    if os.path.lexists(new):
        raise _Stay(f"{rel(new)} already exists")
    unit.mkdir(parents=True, exist_ok=True)
    qdb = old / "qdb"
    for p in sorted(qdb.glob("*.qdb")) if qdb.is_dir() and not qdb.is_symlink() else []:
        to = shared / p.name
        if p.is_symlink() or not p.is_file():
            continue
        if _linked(root, shared):
            kept += 1
            say(f"kept  {rel(p)} with its session: {rel(shared)} is a link")
        elif not os.path.lexists(to):
            shared.mkdir(parents=True, exist_ok=True)
            at = datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")
            mark_qdb(to, unit.name, fw, at)         # first: cut short here, the next run redoes it
            os.rename(p, to)
            say(f"qdb   {rel(p)} -> {rel(to)}")
        elif to.is_file() and not to.is_symlink() and filecmp.cmp(p, to, shallow=False):
            p.unlink()                              # byte for byte the one on file
            say(f"qdb   {rel(p)}: the same file is already in {rel(shared)}")
        else:
            kept += 1
            say(f"kept  {rel(p)} with its session: a different file of that name is "
                f"already in {rel(shared)}")
    try:
        qdb.rmdir()                                 # only when nothing is left in it
    except OSError:
        pass
    os.rename(old, new)
    say(f"moved {rel(old)} -> {rel(new)}")
    path = new / "capture.json"                     # it names its files by full path
    try:
        rec = json.loads(path.read_text())
        fix = {k: str(new / Path(rec[k]).relative_to(old)) for k in ("file", "log", "report")
               if isinstance(rec.get(k), str) and Path(rec[k]).is_relative_to(old)}
        if fix:
            write_json(path, {**rec, **fix})
    except (OSError, ValueError, AttributeError):
        pass
    return kept


def migrate() -> str:
    """Move the flat ``<Vendor>_<Model>_<unit>/<date-time>/`` folders of earlier
    builds into the firmware layout. Returns one line saying what happened (``""``:
    nothing); every move is also a line in ``moved.log`` in the home folder.

    Safe to run at every start, and to be cut short: each move is one rename, so a
    session or a file is always in exactly one place and the next run carries on.
    Nothing is overwritten. A session whose capture is still running stays where it
    is (:func:`find_session` still finds it) until a later start. No link is
    followed, and a session holding a link that the move would break is not moved.
    Whatever cannot be placed stays where it is, and ``moved.log`` says why.
    """
    root = home()
    moved = running = stuck = 0

    def say(line: str) -> None:
        try:
            with open(root / "moved.log", "a") as fh:
                fh.write(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  {line}\n")
        except OSError:
            pass
    try:        # a flat name has exactly two "_": _safe() leaves none inside a part
        flats = sorted(d for d in root.iterdir() if d.name.count("_") == 2)
    except OSError:
        return ""
    for flat in flats:
        if not flat.is_dir():
            continue
        if flat.is_symlink():
            stuck += 1
            say(f"left  {flat.name}: it is a link")
            continue
        here = moved
        for old in _sessions(flat):
            try:
                stuck += _rehome(root, flat, old, say)
                moved += 1
            except _Running:
                running += 1
                say(f"left  {flat.name}/{old.name}: its capture is still running")
            except Exception as exc:                # one session never stops the rest
                if os.path.lexists(old):            # else another diagtui moved it first
                    stuck += 1
                    say(f"left  {flat.name}/{old.name}: {exc}")
        if moved > here:
            try:
                rest = sorted(p.name for p in flat.iterdir() if not _STAMP.fullmatch(p.name))
                if rest:                            # a session left in it has its own line
                    stuck += 1
                    say(f"left  {flat.name}: it still holds what is not a session: "
                        f"{', '.join(rest)}")
                flat.rmdir()                        # only when it is empty now
            except OSError:
                pass
    # What needs the user comes first: the status line is cut at the window's width.
    said = [f"{stuck} item(s) could not be placed: see moved.log in the diagtui folder"] \
        if stuck else []
    if moved:
        said.append(f"{moved} session(s) moved into the folders by firmware")
    if running:
        said.append(f"{running} session(s) stay in place until the capture stops")
    return "; ".join(said)


# ── info.json: identity + SIM read over AT ───────────────────────────────────

class InfoError(Exception):
    pass


def read_info(m: Modem, session: Session, on_progress=None) -> dict:
    """Read the modem's identity and SIM over its AT port; save it as info.json."""
    import serial
    from diagmunge import at, ports
    p = m.role("AT")
    if p is None:
        raise InfoError("this modem has no AT port that answered")
    try:
        ser = ports.open_port(p.node)
    except (serial.SerialException, OSError) as exc:
        raise InfoError(f"could not open {p.node}: {exc}") from exc
    try:
        got = at.identity(ser, m.vendor, on_progress=on_progress)
    finally:
        ports.close(ser)
    out = {"read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "port": p.node, **got}
    write_json(session.folder / "info.json", out)
    return out


def load_info(session: Session) -> dict | None:
    try:
        return json.loads((session.folder / "info.json").read_text())
    except (OSError, ValueError):
        return None
