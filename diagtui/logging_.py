"""DIAG log capture: the screen's side of diaggulp's capture handle.

diaggulp owns the capture: ``diaggulp.start_capture()`` runs it as its
own process with the disarm-on-exit flags, and ``diaggulp.Capture`` finds it
again from ``capture.json`` in the session folder, reports its liveness and
stops it (SIGTERM, wait for the disarming teardown, SIGKILL only after the
timeout) with the teardown's report. Quitting the app leaves a capture running.

What stays here is screen policy: which presets to offer, the disk floor that
stops a capture, and reading a failed capture's log for the status line.
"""
from __future__ import annotations

import json
import os
import shutil
import re
import time
from dataclasses import dataclass
from pathlib import Path

import diaggulp
from diagmunge.ports import Modem
from diagmunge.presets import CAPTURE_PRESETS
from diagtui.store import Session, now_stamp

#: What diaggulp's start_capture() adds to every capture.
DISARM = list(diaggulp.CAPTURE_DISARM)
#: With a log-code list, drop the codes this modem does not advertise instead of
#: refusing the capture: the Signalling presets carry NR5G 0xB821, which an
#: LTE-only EG25-G does not have.
SKIP_UNSUPPORTED = "--skip-unsupported-log-codes"
STOP_TIMEOUT_S = diaggulp.CAPTURE_STOP_TIMEOUT_S
#: Turns diaggulp's percentage disk floor off; diagtui applies its own.
NO_DISKFLOOR = ["--min-free-pct", "0"]
STALL_S = 10.0

#: What the user picks: the shared capture presets (``diagmunge.presets``), each
#: passed to diaggulp as ``--capture-preset <name>``. diaggulp maps a preset to
#: its own options; diagtui keeps no flag table. diaggulp arms F3 and QSH
#: metrics by default, so the log-codes presets turn both off in the data: on an
#: LM960A18 the Signalling preset without that was 93% F3 text.
PRESETS = {key: (p.label, ["--capture-preset", key]) for key, p in CAPTURE_PRESETS.items()}


class LoggingError(Exception):
    pass


#: Free space at which a running capture is stopped. Override with
#: DIAGTUI_DISK_FLOOR_GB. An EM7511 "Everything" capture ran 6.27 MB/s
#: (~22 GB/h), so a disk can go from comfortable to full within one capture.
DISK_FLOOR_BYTES = 5 * 2**30
DISK_WARN_S = 3600.0         # amber: full within the hour
DISK_BAD_S = 900.0           # red: full within 15 minutes


def disk_floor() -> int:
    try:
        return int(float(os.environ["DIAGTUI_DISK_FLOOR_GB"]) * 2**30)
    except (KeyError, ValueError):
        return DISK_FLOOR_BYTES


@dataclass
class DiskOutlook:
    free: int                    # bytes free on the capture's filesystem
    seconds_left: float | None   # until the floor at the current rate; None = not growing
    level: str                   # ok | warn | bad | floor


def disk_outlook(path: str | os.PathLike, rate: float | None,
                 floor: int | None = None) -> DiskOutlook | None:
    """How long until the capture's disk reaches the floor at ``rate`` bytes/s.
    ``None`` when the filesystem cannot be read."""
    floor = disk_floor() if floor is None else floor
    p = Path(path)
    try:
        free = shutil.disk_usage(p if p.is_dir() else p.parent).free
    except OSError:
        return None
    if free <= floor:
        return DiskOutlook(free, 0.0, "floor")
    left = (free - floor) / rate if rate and rate > 0 else None
    level = ("bad" if left is not None and left < DISK_BAD_S else
             "warn" if left is not None and left < DISK_WARN_S else "ok")
    return DiskOutlook(free, left, level)


def asks_for_f3(preset: str) -> bool:
    """Does this preset arm F3? diaggulp arms it unless told not to. An unknown
    preset counts as asking, so it never draws the F3 warning."""
    p = CAPTURE_PRESETS.get(preset)
    return True if p is None else p.f3


def diaggulp_cmd() -> list[str]:
    """The command start_capture() runs (a test seam: tests swap in a stand-in)."""
    return diaggulp.capture_cmd()


def _state_path(s: Session) -> Path:
    return s.folder / "capture.json"


def alive(pid: int | None) -> bool:
    """Is a diaggulp still running under this pid (diaggulp's liveness check)."""
    return diaggulp.capture_alive(pid)


def current(s: Session) -> dict | None:
    """The session's capture record. Its files are in the session folder, wherever
    that is now: the folder may have been moved since the record was written."""
    try:
        rec = json.loads(_state_path(s).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    for k in ("file", "log", "report"):
        if isinstance(rec.get(k), str):
            rec[k] = str(s.folder / Path(rec[k]).name)
    return rec


#: The single-code capture for a census report: only that log code, and none of
#: the other planes diaggulp arms by default (F3 text, QSH trace and metrics,
#: events), so the capture is that code's records and little else.
ONE_CODE_PLANES_OFF = ["--no-ext-msg-f3", "--no-qsh-trace", "--no-qsh-enable",
                       "--no-events-enable"]
#: When to cycle the radio in a single-code capture: by then the modem has
#: settled, and the cycle makes it read the cell's system information again.
RADIO_CYCLE_AT_S = 120
#: How long "Turn the radio off and on now" keeps the radio off.
RADIO_OFF_S = 10


def one_code_args(code: int) -> list[str]:
    """diaggulp options for a capture of ``code`` alone. No skip of unsupported
    codes: a modem that does not offer this code should refuse, loudly."""
    return ["--log-code", f"0x{code:04X}", *ONE_CODE_PLANES_OFF]


def start(m: Modem, s: Session, preset: str | None, log_code: int | None = None,
          label: str | None = None) -> dict:
    """Start a capture of ``preset``, or (with ``log_code``) of that one code."""
    cur = current(s)
    if cur and alive(cur.get("pid")):
        raise LoggingError("a capture is already running for this modem")
    diag = m.role("DIAG")
    if diag is None:
        raise LoggingError("this modem has no DIAG port that answered")
    if log_code is not None:
        preset, args = None, one_code_args(log_code)
        label = label or f"Only log 0x{log_code:04X}"
        out = s.folder / f"diag-{now_stamp()}-0x{log_code:04X}.hdlc"
    else:
        label = PRESETS[preset][0]
        # Ask the preset data, not the argv: diagtui passes only the preset's name,
        # so no "--log-code" appears here to look for.
        args = [SKIP_UNSUPPORTED] if CAPTURE_PRESETS[preset].log_codes else []
        out = s.folder / f"diag-{now_stamp()}-{preset}.hdlc"
    o = disk_outlook(s.folder, None)
    if o is not None and o.level == "floor":
        raise LoggingError(f"only {o.free / 2**30:.1f} GB free on the session's disk, "
                           f"below the {disk_floor() / 2**30:.1f} GB floor "
                           "(DIAGTUI_DISK_FLOOR_GB)")
    # diagtui owns the disk floor: it refuses here and stops a running capture at
    # the floor. diaggulp's own floor is a percentage (5 % of a 460 GB volume is
    # 23 GB), so it refused captures diagtui had offered.
    args += NO_DISKFLOOR
    nmea = m.role("NMEA")
    args += ["--nmea-port", nmea.node] if nmea and preset == "gnss" else ["--no-nmea"]
    meta = {"label": label}
    if log_code is not None:
        meta["one_code"] = f"0x{log_code:04X}"
    cap = diaggulp.start_capture(diag.node, out, state_path=_state_path(s),
                                 preset=preset, args=args, cmd=diaggulp_cmd(),
                                 meta=meta)
    s.update(last_capture=cap.record)
    return cap.record


@dataclass
class Status:
    running: bool
    state: str              # LOGGING | STALLED | STOPPED | NOT STARTED
    bytes: int = 0
    rate: float | None = None
    last_data_s: float | None = None
    label: str = ""
    file: str = ""
    log_tail: str = ""
    preset: str = ""
    ended_alone: str = ""   # diaggulp exited without a Stop: its last error line
    one_code: str = ""      # a single-code capture for a report: the code, "0xB0C0"
    started_at: str = ""    # ISO time the capture started


def _tail(path: str | None, n: int = 6) -> str:
    try:
        return "\n".join(Path(path).read_text(errors="replace").splitlines()[-n:])
    except (OSError, TypeError):
        return ""


_FAILURE = re.compile(r"^(\w+(Error|Exception)\b.*|error: .*|REFUSED: .*|diaggulp: error.*)$")


def failure_line(log_text: str) -> str:
    """The last line of a diaggulp log that says why it failed, or ``""``."""
    hits = [ln.strip() for ln in log_text.splitlines() if _FAILURE.match(ln.strip())]
    return hits[-1] if hits else ""


def status(s: Session, prev: tuple[float, int] | None = None) -> tuple[Status, tuple[float, int]]:
    cur = current(s)
    if not cur:
        return Status(False, "NOT STARTED"), (time.monotonic(), 0)
    try:
        st = os.stat(cur["file"])
        size, age = st.st_size, time.time() - st.st_mtime
    except OSError:
        size, age = 0, None
    now = time.monotonic()
    rate = None
    if prev and now > prev[0]:
        rate = max(0.0, (size - prev[1]) / (now - prev[0]))
    running = alive(cur.get("pid"))
    if running:
        state = "STALLED" if age is not None and age > STALL_S else "LOGGING"
    else:
        state = "STOPPED"
    ended = ""
    # stopping_at: a Stop was sent and diaggulp exited before stopped_at was
    # written. That is our stop, not a capture that ended by itself.
    if not running and "stopped_at" not in cur and "stopping_at" not in cur:
        ended = (failure_line(_tail(cur.get("log"), 40))
                 or "diaggulp ended without a Stop; its log says why")
    return (Status(running, state, size, rate, age, cur.get("label", ""), cur["file"],
                   _tail(cur.get("log")), cur.get("preset") or "", ended,
                   cur.get("one_code") or "", cur.get("started_at") or ""), (now, size))


def stop(s: Session, on_line=None) -> dict:
    """Stop the capture through diaggulp's handle: SIGTERM, the disarming
    teardown, SIGKILL only after the timeout. Shows each disarm's verdict."""
    emit = on_line or (lambda x: None)
    cap = diaggulp.Capture.load(_state_path(s))
    if cap is None or not cap.alive():
        return {"stopped": False, "why": "nothing running"}
    said: list[str] = []

    def progress(done, total, line) -> None:   # the first line says how long it can take
        emit(line if said or not total else f"{line} (can take up to {total} s)")
        said.append(line)
    got = cap.stop(STOP_TIMEOUT_S, on_progress=progress)
    lines = report_lines(got.get("report"))
    for ln in lines:
        emit(ln)
    return {**got, "disarm_lines": lines}


#: Disarm verdicts that leave the modem logging, or say nothing about it.
_LEFT_ON = {"still-flowing", "unknown", "not-verified", "error"}


def stop_headline(res: dict, why: str = "Logging stopped") -> str:
    """The one-line result of a stop, no stronger than the teardown report.

    "the modem's logging is off" only when every disarm was seen to work. A
    disarm the modem ACKed while nothing was flowing is ``unverified``: the
    command went through, but the stop of the flow could not be seen."""
    if res.get("killed"):
        return f"{why}, but the modem may still be logging (forced stop)"
    rep = res.get("report")
    if not rep:
        return f"{why}; no teardown report, so the modem's logging is not confirmed off"
    verdicts = {k: (rep.get("logs") or {}).get(k, {}).get("verdict")
                for k in ("log", "events")}
    verdicts["f3"] = (rep.get("f3") or {}).get("verdict")
    if (rep.get("logs") or {}).get("error"):
        verdicts["log"] = "error"
    left = [k for k, v in verdicts.items() if v in _LEFT_ON]
    if left:
        return f"{why}, but the modem may still be logging ({', '.join(left)} not turned off)"
    if "unverified" in verdicts.values():
        return f"{why}; the modem's logging was turned off (not verifiable: the modem was idle)"
    return f"{why}; the modem's logging is off"


def report_lines(report: dict | None) -> list[str]:
    """One plain line per disarm in diaggulp's teardown report."""
    if not report:
        return []
    out = []
    logs = report.get("logs") or {}
    for key, name in (("log", "Log mask"), ("events", "Event reporting")):
        v = (logs.get(key) or {}).get("verdict")
        if v:
            out.append(f"{name}: {v}")
    qsh = report.get("qsh") or {}
    for key, name in (("trace", "QSH trace"), ("metrics", "QSH metrics")):
        if qsh.get(key):
            out.append(f"{name}: {qsh[key]}")
    f3 = (report.get("f3") or {}).get("verdict")
    if f3:
        out.append(f"F3 level: {f3}")
    return out
