"""Where diagtui keeps what it collects: one folder per modem, one per session.

    $DIAGTUI_HOME (default ~/diagtui)/
      <Vendor>_<Model>_<serial or IMEI tail>/
        <YYYYmmdd-HHMMSS>/           a session: everything from one sitting
          session.json               modem identity, ports, what was run
          info.json                  identity + SIM read over AT
          notes.jsonl                timestamped notes the user added
          diag-<time>.hdlc           raw DIAG log captures (diaggulp)
          qdb/                       files pulled from the modem's DIAG file server
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from diagmunge.ports import Modem, placeholder_serial


def home() -> Path:
    return Path(os.environ.get("DIAGTUI_HOME") or Path.home() / "diagtui")


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "-", s or "").strip("-") or "unknown"


def modem_dir(m: Modem) -> Path:
    """One folder per physical modem: the USB serial, or the IMEI when the serial is a
    factory placeholder shared by every unit (SIMCom ships 0123456789ABCDEF)."""
    tag = (m.serial if not placeholder_serial(m.serial) else "") or m.imei \
        or m.key.replace(":", "-")
    return home() / f"{_safe(m.vendor)}_{_safe(m.short_model or m.product)}_{_safe(tag)}"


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
    """Folder names earlier builds used for this modem (so a capture they started is
    still found, shown and stoppable)."""
    tag = m.serial or (m.imei[-6:] if m.imei else "") or m.key.replace(":", "-")
    old = home() / f"{_safe(m.vendor)}_{_safe(m.model or m.product)}_{_safe(tag)}"
    return [old] if old != modem_dir(m) else []


def _today_sessions(m: Modem) -> list[Path]:
    today = datetime.now().strftime("%Y%m%d")
    out = []
    for d in [modem_dir(m), *legacy_dirs(m)]:
        try:
            out += [p for p in d.iterdir() if p.is_dir() and p.name.startswith(today)]
        except OSError:
            pass
    return sorted(out, key=lambda p: p.name)


def find_session(m: Modem) -> Session | None:
    """Today's newest session for ``m``, without creating anything (for display)."""
    existing = _today_sessions(m)
    return Session(existing[-1]) if existing else None


def open_session(m: Modem) -> Session:
    """The modem's newest session from today if one exists, else a new one."""
    existing = _today_sessions(m)
    if existing:
        s = Session(existing[-1])
    else:
        d = modem_dir(m)
        d.mkdir(parents=True, exist_ok=True)
        s = Session(d / now_stamp())
        s.folder.mkdir()
    s.update(modem={"vendor": m.vendor, "model": m.model, "product": m.product,
                    "firmware": m.firmware, "imei": m.imei, "serial": m.serial,
                    "usb_id": m.vid_pid, "connection": m.bus},
             ports=[{"role": p.role, "node": p.node, "interface": p.interface,
                     "usb_class": p.usb_class, "driver": p.driver} for p in m.ports])
    return s


def new_session(m: Modem) -> Session:
    d = modem_dir(m)
    d.mkdir(parents=True, exist_ok=True)
    s = Session(d / now_stamp())
    s.folder.mkdir()
    return s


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
