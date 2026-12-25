"""diagtui screen: a DOS-utility-style column browser, keyboard only.

    Modems  →  what this modem has  →  the rows for it (actions first, then data)

  ↑ ↓        move; the data column scrolls with the cursor (▲ / ▼ N more on its frame)
  PgUp PgDn  a page at a time
  → / Enter  go in; on an action row, do it; on a row with more behind it, open it
  ← / Esc    go back
  letters    the commands in the bottom legend (they act on the highlighted modem)

The model (``Model``) is pure: keys in, state out; ``draw()`` renders it onto any
canvas (curses for real, ``TextCanvas`` in tests). Slow work runs on threads as a
``Job`` whose progress the screen shows every redraw.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from diaggrok import capture_stats, coverage
from diagmunge import at, ports

from diagtui import census, logging_ as lg, qdb, store

# ── colours (curses pair numbers; TextCanvas ignores them) ───────────────────
NORMAL, BAR, TITLE, HEAD, OK, WARN, BAD, DIM, KEY, BAR_DIM, ACTION = range(1, 12)

ITEMS = ["Details", "Logging", "qdb files", "Notes", "Ports", "Activity", "Folder"]
SPIN = "|/-\\"

HELP = """diagtui — cellular modem logging

Moving around
  Up / Down          move; the right-hand column scrolls with the cursor
  PgUp / PgDn        a page at a time
  Right / Enter      go in. On a ▸ action row, do it. On a port, open its tools.
  Left / Esc         go back

Commands (they act on the highlighted modem; the bottom line shows what applies)
  R   Read modem + SIM details (identity, firmware, IMEI, SIM, IMSI, ICCID, network)
  S   Start DIAG logging (pick what to log)
  X   Stop logging. The modem's logging settings are switched back off.
  D   Download the qdb: every file the modem's DIAG file server offers
  N   Add a note. It is saved with the time, so it lines up with the logs.
  F5  Rescan for modems
  F1  This help
  Q   Quit. Logging that is running keeps running.

Formats the decoder doesn't know yet
  When logging stops, diagtui checks the capture. If the modem sent records in a
  format the decoder doesn't know yet, the Logging page says so and offers
  "Make a report to share": counts only, safe to paste in public. Never share
  the capture itself: it holds your cell's identity.
  A capture of one log code says when to turn the radio off and on. On a modem
  this was tested on, "Turn the radio off and on now" does it once you press Y.

Where things are saved
  ~/diagtui/<Vendor>/<Model>/<Firmware>/<serial or IMEI>/<date-time>/
  activity.log in that folder records everything diagtui did.
  The qdb belongs to a firmware build, so it is kept once, in <Firmware>/qdb/,
  for every modem on that build. A firmware update starts a new <Firmware>
  folder; the Folder page lists a modem's sessions across all of them.
"""


# ── rows ─────────────────────────────────────────────────────────────────────

@dataclass
class Row:
    label: str
    value: str | None = None
    style: int = NORMAL
    action: Callable | None = None      # Enter does this (an ▸ action row)
    hotkey: str = ""                    # shown on the action row
    opens: Callable | None = None       # Enter opens this (a full-screen view)
    note: str = ""                      # dim text after the value (e.g. the raw AT answer)

    @property
    def is_action(self) -> bool:
        return self.action is not None


@dataclass
class Line:
    """One screen line of a Row (a long Row continues on extra Lines)."""
    row: Row
    left: str
    right: str | None
    first: bool


def layout_rows(rows: list[Row], lw: int, width: int) -> list[Line]:
    """Rows → screen lines; a value too long for the column continues under the value."""
    out: list[Line] = []
    vw = max(10, width - lw - 1)
    for r in rows:
        if r.is_action:
            text = f"▸ {r.label}"
            out.append(Line(r, text + (f"  [{r.hotkey}]" if r.hotkey else ""), None, True))
            continue
        if r.value is None:
            text, first = _CTRL.sub(" ", r.label), True
            while len(text) > width:
                cut = text.rfind(" ", 0, width)
                cut = cut if cut > width // 2 else width
                out.append(Line(r, text[:cut], None, first))
                text, first = "  " + text[cut:].lstrip(), False
            out.append(Line(r, text, None, first))
            continue
        val = _CTRL.sub(" ", r.value) + (f"   {r.note}" if r.note else "")
        first = True
        while len(val) > vw:
            cut = val.rfind(" ", 0, vw)
            cut = cut if cut > vw // 2 else vw
            out.append(Line(r, r.label if first else "", val[:cut], first))
            val, first = val[cut:].lstrip(), False
        out.append(Line(r, r.label if first else "", val, first))
    return out


def raw_lines(d: dict, r: dict) -> list[str]:
    """The modem's reply lines for one Details row, as saved in info.json."""
    return (d.get("raw", {}).get(r["cmd"]) or {}).get("lines") or [r["value"]]


def reply_parts(d: dict, r: dict) -> list[str]:
    """A reply as separate fields: one per line, and one per tab-separated field."""
    lines = raw_lines(d, r)
    if not r["ok"]:
        return [r["value"]]
    out = []
    for ln in lines:
        ln = at.strip_prefix(ln, r["cmd"])
        # split on tabs, or on a wide gap that starts a new "Name:" field
        for part in re.split(r"\t+|\s{3,}(?=[A-Za-z][\w ./()#-]{0,30}:)", ln):
            part = " ".join(part.split()).strip(" |")
            if part:
                out.append(part)
    return out or ["(empty)"]


def short_vendor(v: str) -> str:
    return {"Sierra Wireless": "Sierra"}.get(v, v)


def modem_label(m: ports.Modem) -> str:
    return f"{short_vendor(m.vendor)} {m.short_model}".strip() if m.model else m.vendor


def _mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 1e5 else f"{n / 1e3:.1f} kB"


def _clock(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}" if sec < 3600 else f"{sec // 3600}:{sec % 3600 // 60:02d}h"


# ── state ────────────────────────────────────────────────────────────────────

@dataclass
class Prompt:
    kind: str                       # confirm | pick | text
    text: str
    on_done: object                 # callable(value) ; value None = cancelled
    options: list = field(default_factory=list)   # pick: [(label, value)]
    sel: int = 0
    value: str = ""


@dataclass
class Pager:
    title: str
    lines: list[str]
    top: int = 0
    refresh: Callable | None = None   # a live view: called each redraw for fresh lines
    keys: Callable | None = None      # extra key handler for a live view


@dataclass
class Job:
    what: str                       # "Downloading the qdb"
    started: float = field(default_factory=time.monotonic)
    last: str = ""                  # the latest progress line
    done: str | None = None         # final message once finished
    ended: float | None = None
    hold: bool = False              # it puts the modem back: Q and F5 wait for it


class Model:
    def __init__(self, scan=ports.find_modems, probe_fn=None, threads: bool = True) -> None:
        self.scan_fn = scan
        self.probe_fn = probe_fn or (lambda m: (ports.probe_modem(m), ports.identify(m)))
        self.threads = threads
        self.lock = threading.Lock()
        self.modems: list[ports.Modem] = []
        self.ready: set[str] = set()
        self.jobs: dict[str, Job] = {}           # modem key → its running (or just-ended) job
        self.col = 0                             # focused column: 0 modems, 1 items, 2 data
        self.sel = [0, 0, 0]
        self.top2 = 0                            # first visible line of the data column
        self.view = (22, 70, 28)                 # (label width, column width, visible lines)
        self.message = "Looking for modems…"
        self.notice = ""                         # said once, when a scan settles
        self.scans = 0                           # F5 during a port check starts another
        self.prompt: Prompt | None = None
        self.pager: Pager | None = None
        self.quit = False
        self.quit_armed = False                  # Q pressed once while a capture runs
        self.cursor: tuple[int, int] | None = None   # screen (row, col) of the focused row
        self.rates: dict[str, tuple] = {}
        self.tails: dict[str, list] = {}         # modem key → [capture path, Tail, last poll]
        self.radio_left_off: dict[str, tuple] = {}   # modem key → (capture, what to type)
        self.tick = 0

    # ── helpers ──────────────────────────────────────────────────────────────
    @property
    def modem(self) -> ports.Modem | None:
        return self.modems[self.sel[0]] if self.modems and self.sel[0] < len(self.modems) else None

    @property
    def item(self) -> str:
        return ITEMS[self.sel[1]]

    def say(self, text: str, m: ports.Modem | None = None) -> None:
        with self.lock:
            self.message = text
        if m is not None:
            self.log(m, text)

    def log(self, m: ports.Modem, text: str) -> None:
        s = store.find_session(m)
        if s is None:
            if m.key not in self.ready:     # its firmware, and so its folder, is not
                return                      # known yet: no session just for this line
            s = store.open_session(m)
        try:
            s.activity(text)
        except OSError:
            pass

    def bg(self, fn, daemon: bool = True) -> None:
        if self.threads:
            threading.Thread(target=fn, daemon=daemon).start()
        else:
            fn()

    def busy(self, m: ports.Modem) -> Job | None:
        j = self.jobs.get(m.key)
        return j if j and j.done is None else None

    def held(self) -> Job | None:
        """A running job that changes a modem and puts it back."""
        return next((j for j in self.jobs.values() if j.hold and j.done is None), None)

    def _wait_for_held(self, key: str) -> bool:
        j = self.held()
        if j:
            self.message = f"{j.what}: {key} works once that is done."
        return bool(j)

    def run_job(self, m: ports.Modem, what: str, fn: Callable[[Job], str],
                hold: bool = False) -> None:
        """Run ``fn(job)`` on a thread; it returns the final message. Progress shows live.

        ``hold``: the job changes the modem and puts it back. Q and F5 wait for
        it, and its thread is not a daemon, so the interpreter does not exit
        under it whatever ends the app."""
        job = Job(what, hold=hold)
        self.jobs[m.key] = job
        self.say(f"{what}…", m)

        def run():
            try:
                msg = fn(job)
            except Exception as exc:          # shown, logged, never a silent hang
                msg = f"{what} failed: {exc}"
            job.ended = time.monotonic()
            job.done = f"{msg}  (took {_clock(job.ended - job.started)})"
            self.say(job.done, m)
        self.bg(run, daemon=not hold)

    def disk_guard(self, now: float | None = None) -> list[str]:
        """Stop any capture whose disk reached the floor. Called from the
        app loop for EVERY modem, not just the one on screen. The stop is the
        normal one: SIGTERM, so diaggulp turns the modem's logging off. Returns
        the keys of the modems it stopped."""
        now = time.monotonic() if now is None else now
        if now - getattr(self, "_disk_checked", -1e9) < 2.0:
            return []
        self._disk_checked = now
        stopped = []
        for m in list(self.modems):
            if self.busy(m) or not logging_running(m):
                continue
            s = store.find_session(m)
            cur = lg.current(s) if s else None
            o = lg.disk_outlook(cur["file"], None) if cur and cur.get("file") else None
            if o is None or o.level != "floor":
                continue
            why = (f"Disk nearly full ({o.free / 2**30:.1f} GB free, floor "
                   f"{lg.disk_floor() / 2**30:.1f} GB): stopping {m.model} logging")
            self.say(why, m)

            def work(job: Job, s=s, m=m) -> str:
                res = lg.stop(s, on_line=lambda x: (setattr(job, "last", x), self.log(m, x)))
                return lg.stop_headline(res, "Stopped for low disk")
            self.run_job(m, why, work)
            stopped.append(m.key)
        return stopped

    # ── scanning ─────────────────────────────────────────────────────────────
    def rescan(self) -> None:
        self.modems = self.scan_fn()
        self.ready = set()
        self.scans += 1
        scan = self.scans
        self.sel[0] = min(self.sel[0], max(0, len(self.modems) - 1))
        self.message = f"{len(self.modems)} modem(s) found; checking their ports…"
        if not self.modems:
            self.message = self.notice or "No modem found on USB or PCIe. Plug one in, F5."
            self.notice = ""
        busy_ports = lg_busy_ports()
        for m in self.modems:
            def one(m=m):
                for p in m.ports:
                    if p.node in busy_ports:
                        p.role, p.how = "DIAG", "in use by diagtui logging"
                try:
                    self.probe_fn(m)
                finally:
                    with self.lock:
                        if scan == self.scans:      # not once F5 has started another scan
                            self.ready.add(m.key)
                            if len(self.ready) == len(self.modems):
                                self.message = (self.notice
                                                or f"{len(self.modems)} modem(s) ready.")
                                self.notice = ""
            self.bg(one)

    # ── keys ─────────────────────────────────────────────────────────────────
    def key(self, k: str) -> None:
        """``k``: 'UP','DOWN','LEFT','RIGHT','ENTER','ESC','PGUP','PGDN','F1','F5','BS' or a char."""
        if self.prompt:
            return self._prompt_key(k)
        if self.pager:
            return self._pager_key(k)
        # Quitting while a capture runs takes a second Q in a row; any other key
        # just carries on. Nothing waits on an answer.
        armed, self.quit_armed = self.quit_armed, False
        if k in ("UP", "DOWN", "PGUP", "PGDN"):
            self._move(k)
        elif k in ("RIGHT", "ENTER"):
            self._go_in(k)
        elif k in ("LEFT", "ESC"):
            self.col = max(0, self.col - 1)
        elif k == "F1":
            self.pager = Pager("Help", HELP.splitlines())
        elif k == "F5":
            if not self._wait_for_held("F5"):   # a rescan asks the same AT port who it is
                self.rescan()
        elif k.upper() == "Q":
            if self._wait_for_held("Q"):        # quitting now would leave the radio off
                pass
            elif armed or not any(logging_running(m) for m in self.modems):
                self.quit = True
            else:
                self.quit_armed = True
                self.message = "Logging keeps running after you quit. Press Q again to quit."
        elif k.upper() in COMMANDS and self.modem is not None:
            COMMANDS[k.upper()](self, self.modem)

    def lines(self) -> list[Line]:
        lw, width, _vis = self.view
        return layout_rows(self.rows(self.modem, self.item), lw, width) if self.modem else []

    def _move(self, k: str) -> None:
        step = {"UP": -1, "DOWN": 1, "PGUP": -self.view[2], "PGDN": self.view[2]}[k]
        if self.col == 0:
            self.sel[0] = min(max(0, len(self.modems) - 1), max(0, self.sel[0] + step))
            self.sel[2], self.top2 = 0, 0
        elif self.col == 1:
            self.sel[1] = min(len(ITEMS) - 1, max(0, self.sel[1] + step))
            self.sel[2], self.top2 = 0, 0
        else:
            n = len(self.lines())
            self.sel[2] = min(max(0, n - 1), max(0, self.sel[2] + step))
            self._scroll_to_cursor()

    def _scroll_to_cursor(self) -> None:
        vis = self.view[2]
        if self.sel[2] < self.top2:
            self.top2 = self.sel[2]
        elif self.sel[2] >= self.top2 + vis:
            self.top2 = self.sel[2] - vis + 1

    def _go_in(self, k: str) -> None:
        m = self.modem
        if m is None:
            return
        if self.col < 2:
            if self.col == 0 and m.key not in self.ready:
                self.say("Still checking this modem's ports, one moment…")
                return
            self.col += 1
            if self.col == 2:
                # land on the first data line, not on an action row, when arriving with →
                lines = self.lines()
                if k == "RIGHT":
                    self.sel[2] = 0
                self.top2 = 0
                if not lines:
                    self.col = 1
            return
        lines = self.lines()
        if not lines:
            return
        row = lines[min(self.sel[2], len(lines) - 1)].row
        if row.action:
            row.action()
        elif row.opens:
            row.opens()

    def _pager_key(self, k: str) -> None:
        pg = self.pager
        if pg.keys and pg.keys(k):
            return
        page = max(1, self.view[2])
        if k in ("ESC", "LEFT") or (k.upper() == "Q" and not pg.keys):
            self.pager = None
        elif k == "DOWN":
            pg.top = min(max(0, len(pg.lines) - 1), pg.top + 1)
        elif k == "UP":
            pg.top = max(0, pg.top - 1)
        elif k == "PGDN":
            pg.top = min(max(0, len(pg.lines) - page), pg.top + page)
        elif k == "PGUP":
            pg.top = max(0, pg.top - page)

    def _prompt_key(self, k: str) -> None:
        p = self.prompt
        done = None
        if p.kind == "confirm":
            if k.upper() == "Y":
                done = (True,)
            elif k.upper() == "N" or k == "ESC":
                done = (None,)
            else:           # any other key is a no, and then does what it always does
                self.prompt = None
                p.on_done(None)
                return self.key(k)
        elif p.kind == "pick":
            if k == "UP":
                p.sel = max(0, p.sel - 1)
            elif k == "DOWN":
                p.sel = min(len(p.options) - 1, p.sel + 1)
            elif k in ("ENTER", "RIGHT"):
                done = (p.options[p.sel][1],)
            elif k in ("ESC", "LEFT"):
                done = (None,)
        else:  # text
            if k == "ENTER":
                done = (p.value.strip() or None,)
            elif k == "ESC":
                done = (None,)
            elif k == "BS":
                p.value = p.value[:-1]
            elif len(k) == 1 and k.isprintable():
                p.value += k
        if done is not None:
            self.prompt = None
            p.on_done(done[0])

    # ── what the data column holds ───────────────────────────────────────────
    def rows(self, m: ports.Modem | None, item: str) -> list[Row]:
        if m is None:
            return [Row("No modem selected.", style=DIM)]
        out: list[Row] = []
        j = self.jobs.get(m.key)
        if j and (j.done is None or time.monotonic() - (j.ended or 0) < 8):
            out += job_rows(j, self.tick)
        out += ROWS[item](self, m)
        return out

    def item_badge(self, m: ports.Modem, item: str) -> tuple[str, int]:
        s = store.find_session(m)
        if item == "Logging" and s and logging_running(m):
            return "● LIVE", OK
        if item == "qdb files":             # on file for its firmware, whoever pulled it
            n = len(store.qdb_files(m))
            return (f"{n}", NORMAL) if n else ("", NORMAL)
        if item == "Notes" and s:
            n = len(s.notes())
            return (f"{n}", NORMAL) if n else ("", NORMAL)
        if item == "Details" and s and store.load_info(s):
            return "read", DIM
        return "", NORMAL

    def legend(self) -> list[tuple[str, str]]:
        if self.prompt:
            return {"confirm": [("Y", "Yes"), ("N", "No")],
                    "pick": [("↑↓", "Choose"), ("Enter", "OK"), ("Esc", "Cancel")],
                    "text": [("Enter", "Save"), ("Esc", "Cancel")]}[self.prompt.kind]
        if self.pager:
            extra = getattr(self.pager, "legend", None) or []
            return extra + [("↑↓", "Line"), ("PgUp/PgDn", "Page"), ("Esc", "Back")]
        keys = [("F1", "Help")]
        m = self.modem
        if m is not None and m.key in self.ready:
            if m.role("AT"):
                keys.append(("R", "Read details"))
            if m.role("DIAG"):
                keys.append(("X", "Stop log") if logging_running(m) else ("S", "Start log"))
                keys.append(("D", "Get qdb"))
            keys.append(("N", "Note"))
        keys += [("F5", "Rescan"), ("Q", "Quit")]
        return keys


def job_rows(j: Job, tick: int) -> list[Row]:
    if j.done is None:
        el = _clock(time.monotonic() - j.started)
        rows = [Row(f"{SPIN[tick % 4]} IN PROGRESS: {j.what}  {el}", style=WARN)]
        if j.last:
            rows.append(Row(f"  {j.last}", style=DIM))
    else:
        rows = [Row(f"✓ {j.done}" if "failed" not in j.done else f"✗ {j.done}",
                    style=OK if "failed" not in j.done else BAD)]
    return rows + [Row("")]


# ── per-item rows ────────────────────────────────────────────────────────────

def rows_details(md: Model, m: ports.Modem) -> list[Row]:
    s = store.find_session(m)
    rows = [Row("Read modem + SIM details", action=lambda: cmd_read(md, m), hotkey="R")
            ] if m.role("AT") else []
    rows += [Row(""), Row("Model", m.model or "?"), Row("Firmware", m.firmware or "?"),
             Row("Connection", f"{m.bus}  {m.vid_pid}"),
             Row("Serial number", m.serial or "-",
                 note="(factory placeholder)" if ports.placeholder_serial(m.serial) else "")]
    d = store.load_info(s) if s else None
    if d:
        rows += [Row(""), Row(f"Read at {d['read_at'][11:19]} UTC over {d['port']}", style=DIM)]
        for r in d["rows"]:
            parts = reply_parts(d, r)
            # ok: the answer in words. Not ok: why, when the modem's own words are
            # only "ERROR"; a real failure keeps those words, dimmed.
            plain = (at.explain(r["cmd"], r["value"]) if r["ok"]
                     else at.explain_error(r["cmd"], raw_lines(d, r), d["rows"]))
            for i, part in enumerate(parts):
                if i == 0 and plain:
                    rows.append(Row(r["label"], plain, note=f"[{part}]"))
                else:
                    rows.append(Row(r["label"] if i == 0 else "", part,
                                    style=NORMAL if r["ok"] else DIM))
    return rows


def rows_logging(md: Model, m: ports.Modem) -> list[Row]:
    s = store.find_session(m)
    live = logging_running(m)
    rows: list[Row] = []
    if m.role("DIAG"):
        rows.append(Row("Stop logging", action=lambda: cmd_stop(md, m), hotkey="X") if live
                    else Row("Start logging…", action=lambda: cmd_start(md, m), hotkey="S"))
    else:
        rows.append(Row("This modem has no DIAG port that answered, so it cannot log.",
                        style=DIM))
    if not s:
        return rows
    prev = md.rates.get(m.key)
    st, now = lg.status(s, prev)
    if prev is None or now[0] - prev[0] >= 1.0:     # a rate over ≥1 s, not per redraw
        md.rates[m.key] = now
    if st.state != "NOT STARTED":
        style = {"LOGGING": OK, "STALLED": WARN}.get(st.state, DIM)
        rows += [Row(""), Row("State", st.state, style), Row("What", st.label),
                 Row("Size", _mb(st.bytes)),
                 Row("Rate", "-" if st.rate is None else f"{st.rate / 1e3:.1f} kB/s"),
                 Row("Last data", "-" if st.last_data_s is None
                     else f"{st.last_data_s:.0f} s ago"),
                 Row("File", Path(st.file).name)]
        rows += disk_rows(st)
        if st.ended_alone:
            rows.append(Row(f"⚠ The capture ended by itself: {st.ended_alone}", style=BAD))
            seen = md.__dict__.setdefault("ended_logged", set())
            if st.file not in seen:          # once per capture, not per redraw
                seen.add(st.file)
                md.log(m, f"Capture ended by itself: {st.ended_alone}")
        if st.state == "STALLED":
            rows.append(Row("No new data for a while: the modem may be idle.", style=WARN))
        left_off = getattr(md, "radio_left_off", {}).get(m.key)
        if left_off and left_off[0] == st.file:
            rows.append(Row(f"⚠ {left_off[1]}", style=BAD))
        if st.one_code and st.running:
            rows += radio_cycle_hint(st, md, m)
        if st.file:
            rows += live_breakdown(md, m, Path(st.file), live, st.preset)
    caps = sorted(s.folder.glob("diag-*.hdlc"))
    if caps:
        rows += [Row(""), Row("Captures this session (Enter checks one)", style=HEAD)]
        rows += [Row(c.name, _mb(c.stat().st_size), opens=(lambda c=c: open_check(md, m, c)),
                     note="checked" if c.with_suffix(".check.json").exists() else "")
                 for c in caps]
    rows += unknown_rows(md, m, s, live)
    return rows


RADIO_CYCLE_ASK = (f"Turn the radio off for {lg.RADIO_OFF_S} s and back on? "
                   "Its connection drops meanwhile.")
#: The action row while that question is up. Short: an action row is cut, not
#: wrapped, and it must be whole in an 80-column window.
RADIO_CYCLE_ASK_ROW = "Radio off and on?  Y / N"


def radio_cycle_offered(m: ports.Modem) -> bool:
    """Only with an AT port, and only for a model the action was tested on."""
    return bool(m.role("AT")) and at.radio_cycle_supported(m.vendor, m.model)


def radio_cycle_hint(st: lg.Status, md: Model, m: ports.Modem) -> list[Row]:
    """A single-code capture: when to make the modem read system information again,
    and the action that does it where it is offered."""
    try:
        el = (datetime.now().astimezone() - datetime.fromisoformat(st.started_at)).total_seconds()
    except (TypeError, ValueError):
        el = None
    when = lg.RADIO_CYCLE_AT_S
    if el is not None and el >= when:
        head = f"Now ({_clock(el)} in): turn the radio off and on once."
    else:
        head = (f"At about {_clock(when)} in"
                + (f" (now {_clock(el)})" if el is not None else "")
                + ": turn the radio off and on once.")
    if radio_cycle_offered(m):
        # While the Y/N is up, the row under the cursor is the question too.
        asking = md.prompt is not None and md.prompt.text == RADIO_CYCLE_ASK
        return [Row(""), Row(head, style=WARN),
                Row(RADIO_CYCLE_ASK_ROW if asking else "Turn the radio off and on now",
                    action=lambda: cmd_radio_cycle(md, m)),
                Row(f"  It asks first (Y / N), then sends AT+CFUN=4 on the AT port, waits "
                    f"{lg.RADIO_OFF_S} s and sends AT+CFUN=1. Logging keeps running. The "
                    "modem then reads the cell's system information again.", style=DIM),
                Row("  Then let it run a minute more, and Stop (X).", style=DIM)]
    return [Row(""), Row(head, style=WARN),
            Row("  Airplane mode on, wait 10 s, off; or on the AT port AT+CFUN=4, then "
                "AT+CFUN=1. The modem then reads the cell's system information again.",
                style=DIM),
            Row("  Then let it run a minute more, and Stop (X).", style=DIM)]


def session_unknowns(s: store.Session) -> list[tuple[Path, list[census.Unknown]]]:
    """Each checked capture of the session with the formats the decoder refused."""
    out = []
    for cap in sorted(s.folder.glob("diag-*.hdlc"), reverse=True):
        try:
            res = json.loads(cap.with_suffix(".check.json").read_text())
        except (OSError, ValueError):
            continue
        us = census.unknown_versions(res)
        if us:
            out.append((cap, us))
    return out


def unknown_rows(md: Model, m: ports.Modem, s: store.Session, live: bool) -> list[Row]:
    """The notice, the report actions, and the reports already made."""
    found = session_unknowns(s)
    reports = census.saved_reports(s.folder)
    if not found and not reports:
        return []
    rows = [Row(""), Row("Formats the decoder doesn't know yet", style=HEAD)]
    tools = [n for n, path in (("QCSuper", census.oracles()["qcsuper"]),
                               ("tshark", census.oracles()["tshark"])) if path]
    for cap, us in found:
        rows.append(Row(f"In {cap.name}:", style=DIM))
        rows += [Row(f"  {u.line}", style=WARN) for u in us]
        rows.append(Row("Make a report to share",
                        action=lambda cap=cap, us=us: cmd_census(md, m, cap, us)))
        if tools:
            rows.append(Row(f"Make a fuller report (adds {' and '.join(tools)})",
                            action=lambda cap=cap, us=us: cmd_census(md, m, cap, us, True)))
        if not live and m.role("DIAG"):
            for code in dict.fromkeys(u.code for u in us):
                rows.append(Row(f"Capture only {census.plain_name(code)} for a report…",
                                action=lambda code=code: cmd_one_code(md, m, code)))
    if reports:
        rows.append(Row("Reports to share (Enter shows one)", style=DIM))
        rows += [Row(r.name, _mb(r.stat().st_size),
                     opens=lambda r=r: show_report(md, r)) for r in reports]
    rows.append(Row("Share a report's text only, never a capture: captures hold your "
                    "cell's identity.", style=DIM))
    return rows


def _hours(sec: float) -> str:
    return f"{sec / 60:.0f} min" if sec < 3600 else f"{sec / 3600:.1f} h"


def disk_rows(st: lg.Status) -> list[Row]:
    """Free space on the capture's disk, and how long until the floor."""
    if not st.file or not st.running:
        return []
    o = lg.disk_outlook(st.file, st.rate)
    if o is None:
        return []
    free = f"{o.free / 2**30:.1f} GB free"
    if o.level == "floor":
        return [Row("Disk", f"{free}: at the floor, stopping", style=BAD)]
    if o.seconds_left is None:
        return [Row("Disk", free, style=DIM)]
    style = {"bad": BAD, "warn": WARN}.get(o.level, NORMAL)
    return [Row("Disk", f"{free} · full in ~{_hours(o.seconds_left)}", style=style)]


#: The name column of the live tables. "0xB8B5 v0x00030000 " alone is 19 of it;
#: 28 leaves "0xB0C0 v0x02 LTE_RRC_OTA_MSG" whole. A row is then 66 wide, one less
#: than the page at 120 columns, so the words after it wrap at the gap before them.
NAME_W = 28
_NUMBERS_W = 9 + 9 + 12 + 6          # msgs/s, kB/s, total, share
#: More versions than this on one code and what is read there is no version (a
#: counter or a type number, say), with or without a parser for the code. Seen on
#: modems: a version takes one or two values in a capture, such a field six or more.
VERSIONS_MAX = 4


def name_width(md: Model) -> int:
    """NAME_W, plus what a wide window has to spare after the numbers, a trailing
    "  no parser" and one free column, so that "  quiet" after it wraps at its gap
    (up to 44, the capture check's name column)."""
    spare = getattr(md, "view", (0, 0, 0))[1] - (2 + NAME_W + _NUMBERS_W + 11 + 1)
    return NAME_W + max(0, min(spare, 44 - NAME_W))


def pair_rows(st, now: float, n: int = 12) -> list:
    """The ``n`` busiest (log code, version) rows of the last 10 s. A code with
    more than VERSIONS_MAX versions is one row, keyed by the code alone and holding
    the code's own counts, so its share of the data is not spread over a row per
    byte value. A record with no version ("v-") is not one of them, so a code the
    registry says has no version is its one "v-" row. Versions are never forgotten,
    so a code that has one row keeps it."""
    seen: dict[int, int] = {}
    for code, version in st.log_versions:
        if version is not None:
            seen[code] = seen.get(code, 0) + 1
    many = {c for c, k in seen.items() if k > VERSIONS_MAX}
    if not many:
        return st.top_codes(n, by="rate", kind=capture_stats.LOG_VERSION, window_s=10, now=now)
    rows = [r for r in st.rows(capture_stats.LOG_VERSION, 10, now) if r.key[0] not in many]
    rows += [r for r in st.rows(capture_stats.LOG, 10, now) if r.key in many]
    rows.sort(key=lambda r: (-r.rate, -r.count, (r.key, -2) if isinstance(r.key, int) else
                             (r.key[0], -1 if r.key[1] is None else r.key[1])))
    return rows[:n]


def live_breakdown(md: Model, m: ports.Modem, cap: Path, live: bool,
                   preset: str = "") -> list[Row]:
    """What is coming in, per type and per (log code, version), read from the
    capture as it grows. A pair diaggrok has no parser for is marked.

    Live only: a stopped capture shows its saved check instead (rates over a file
    read in one go would be meaningless)."""
    if not live:
        saved = cap.with_suffix(".check.json")
        if not saved.exists():
            return [Row(""), Row("Stopped. Enter on the capture below checks it.", style=DIM)]
        res = json.loads(saved.read_text())
        rows = [Row(""), Row(f"{'Checked: what flowed':<26}{'messages':>12}{'MB':>9}", style=HEAD)]
        rows += [Row(f"  {c['name'][:24]:<24}{c['count']:>12,}{c['bytes'] / 1e6:>9.2f}")
                 for c in res["categories"]]
        bad = sum(1 for p in res["parsers"] if p["status"] != "parsed")
        rows.append(Row(f"{len(res['parsers'])} log code/version pairs, {bad} without a parser",
                        style=WARN if bad else DIM))
        return rows
    t = md.tails.get(m.key)
    if t is None or t[0] != cap:
        # start near the end: the breakdown is about what is coming in now
        start = max(0, cap.stat().st_size - (1 << 20)) if cap.exists() else 0
        stats = capture_stats.Stats(log_version=coverage.version_reader())
        t = md.tails[m.key] = [cap, capture_stats.Tail(cap, stats, start=start), 0.0]
    now = time.monotonic()
    if now - t[2] >= 0.5:
        t[1].poll(now)
        t[2] = now
    st = t[1].stats
    if not st.total.count:
        return [Row(""), Row("Waiting for data…", style=DIM)]
    total = st.rates(10, now)["total"][1]
    nw = name_width(md)
    rows = [Row(""), Row(f"{'Coming in (last 10 s)':<{nw + 2}}{'msgs/s':>9}{'kB/s':>9}"
                         f"{'total':>12}", style=HEAD)]
    for r in sorted(st.rows("category", 10, now), key=lambda r: -r.byte_rate):
        rows.append(Row(f"  {r.name[:nw]:<{nw}}{r.rate:>9.1f}{r.byte_rate / 1e3:>9.1f}"
                        f"{r.count:>12,}"))
    rows += f3_warning(st, preset, now)
    top = pair_rows(st, now)
    if top:
        rows += [Row(""), Row(f"{'Top log codes and versions':<{nw + 2}}{'msgs/s':>9}"
                              f"{'kB/s':>9}{'total':>12}{'share':>6}", style=HEAD)]
        for r in top:
            share = r.byte_rate / max(1e-9, total) * 100
            quiet = r.last_seen is not None and now - r.last_seen > 10
            if isinstance(r.key, int):      # a whole code: its version byte is no version
                # "no parser" only when no record of the code had one
                code, version = r.key, "v?"
                nop = all(k in st.version_assumed for k in st.log_versions if k[0] == code)
            else:
                # An assumed version is a record no parser takes: the check's "no parser".
                code, nop = r.key[0], r.key in st.version_assumed
                version = coverage.version_label(code, r.key[1], nop)
            name = f"0x{code:04X} {version} {coverage.pair_name(code)}"
            rows.append(Row(f"{'✗' if nop else ' '} {name[:nw]:<{nw}}{r.rate:>9.1f}"
                            f"{r.byte_rate / 1e3:>9.1f}{r.count:>12,}{share:>5.0f}%"
                            + ("  no parser" if nop else "") + ("  quiet" if quiet else ""),
                            style=WARN if nop or share >= 50 else DIM if quiet else NORMAL))
    if st.version_errors:       # a "v?" row is the code's own count, so it holds them
        rows.append(Row(f"{st.version_errors:,} log record(s) are in no row above, or only "
                        "in a v? row: their version could not be read.", style=WARN))
    rows.append(Row(f"{st.total.count:,} frames since this view opened · {st.bad_crc} bad "
                    "checksum", style=DIM))
    return rows


def f3_warning(st: capture_stats.Stats, preset: str, now: float) -> list[Row]:
    """F3 is over half of what is coming in, on a preset that did not arm it.

    The F3 mask is sticky on the modem, so an earlier tool can leave it on; this
    capture did not arm it, so stopping will not turn it off either."""
    if not preset or lg.asks_for_f3(preset):
        return []
    share = st.f3_share(10, now)
    if share is None or share <= 0.5:
        return []
    return [Row(f"⚠ Debug messages (F3) are {share * 100:.0f}% of the data, but this "
                "preset does not turn them on.", style=WARN),
            Row("  Another tool probably left them on: the setting stays on the modem.",
                style=WARN)]


def open_check(md: Model, m: ports.Modem, cap: Path) -> None:
    """Enter on a capture: check it (or show the saved check) full screen."""
    from diagtui import check
    saved = cap.with_suffix(".check.json")

    def show(res: dict) -> None:
        md.pager = Pager(f"Capture check · {cap.name}",
                         check.report_lines(res, NORMAL, HEAD, OK, WARN, BAD, DIM))
    if saved.exists() and saved.stat().st_mtime >= cap.stat().st_mtime:
        show(json.loads(saved.read_text()))
        return
    if logging_running(m) and lg.current(store.find_session(m)).get("file") == str(cap):
        md.say("This capture is still being written. Stop logging (X) first, then check it.")
        return

    def work(job: Job) -> str:
        res = check.run(cap, on_line=lambda x: setattr(job, "last", x))
        show(res)
        bad = sum(1 for p in res["parsers"] if p["status"] != "parsed")
        return f"Capture checked: {len(res['parsers'])} code/version pairs, {bad} without a parser"
    md.run_job(m, f"Checking {cap.name}", work)


def rows_qdb(md: Model, m: ports.Modem) -> list[Row]:
    """The qdb on file for this modem's firmware build. The ✓ is about the build:
    it shows for every unit on it, whichever unit did the download."""
    rows: list[Row] = []
    if m.role("DIAG"):
        rows += [Row("Download every file the modem serves", action=lambda: cmd_qdb(md, m),
                     hotkey="D"),
                 Row("Just list what it serves", action=lambda: cmd_qdb_list(md, m))]
    else:
        rows.append(Row("This modem has no DIAG port that answered.", style=DIM))
    files = store.qdb_files(m)
    if not files:
        rows += [Row(""), Row("None on file yet for this firmware." if m.firmware
                              else "None on file yet for this modem.", style=DIM)]
        return rows
    rows += [Row(""), Row(f"✓ On file for firmware {m.firmware}" if m.firmware else
                          "✓ On file for this modem (its firmware is not known)", style=OK)]
    for p in files:
        rows.append(Row(f"qdb {p.stem[:8]}…", _mb(p.stat().st_size), note=p.name))
        src = store.qdb_source(p)
        if src.get("unit"):
            who = ("this modem" if src["unit"] == store.unit_tag(m)
                   else f"another modem ({src['unit']})")
            rows.append(Row("", f"downloaded {str(src.get('at', ''))[:19].replace('T', ' ')} "
                                f"from {who}", style=DIM))
    rows += [Row(""), Row(f"Kept in {store.qdb_dir(m)}", style=DIM)]
    return rows


def rows_notes(md: Model, m: ports.Modem) -> list[Row]:
    s = store.find_session(m)
    rows = [Row("Add a note", action=lambda: cmd_note(md, m), hotkey="N")]
    notes = s.notes() if s else []
    if notes:
        rows.append(Row(""))
        rows += [Row(n["t"][11:19], n["text"]) for n in notes]
    return rows


def port_role_name(role: str) -> str:
    """``AT2`` → ``AT (2nd)``, ``AT3`` → ``AT (3rd)``; other roles as they are."""
    if ports.is_at(role) and role != "AT":
        n = int(role[2:])
        suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"AT ({n}{suffix})"
    return role


def rows_ports(md: Model, m: ports.Modem) -> list[Row]:
    names = {"?": "unknown"}
    rows = [Row("Enter on a port opens its tools.", style=DIM), Row("")]
    for p in m.ports:
        rows.append(Row(p.node or "(USB, no port)",
                        f"{names.get(p.role) or port_role_name(p.role):<9} if{p.interface}  {p.usb_class}  "
                        f"{p.driver}", opens=(lambda p=p: open_port_tools(md, m, p))))
    return rows


def rows_activity(md: Model, m: ports.Modem) -> list[Row]:
    s = store.find_session(m)
    lines = s.activity_lines() if s else []
    return [Row(ln[11:]) for ln in lines] or [Row("Nothing yet.", style=DIM)]


def rows_folder(md: Model, m: ports.Modem) -> list[Row]:
    """The session's files, then every session of this unit across firmware builds."""
    s = store.find_session(m)
    rows = [Row(str(s.folder), style=HEAD)] + [
        Row(str(p.relative_to(s.folder)), _mb(p.stat().st_size)) for p in s.files()
    ] if s else [Row("Nothing saved yet for this modem today.", style=DIM)]
    past = store.history(m)
    if past:
        rows += [Row(""), Row("This modem's sessions, newest first", style=HEAD)]
        rows += [Row(f"{p.name}  " + ("not yet moved to its firmware folder" if not fw else
                                      "firmware not known" if fw == store.UNKNOWN_FW
                                      else f"firmware {fw}")
                     + ("   this session" if s and p == s.folder else "")) for p, fw in past]
    return rows


ROWS = {"Details": rows_details, "Logging": rows_logging, "qdb files": rows_qdb,
        "Notes": rows_notes, "Ports": rows_ports, "Activity": rows_activity,
        "Folder": rows_folder}


# ── commands (one key each, on the highlighted modem) ────────────────────────

def logging_running(m: ports.Modem) -> bool:
    s = store.find_session(m)
    if not s:
        return False
    cur = lg.current(s)
    return bool(cur and lg.alive(cur.get("pid")))


def lg_busy_ports() -> set[str]:
    out, root = set(), store.home()
    # <Vendor>/<Model>/<Firmware>/<unit>/<session>, and the flat folders of earlier builds
    for cap in ([*root.glob("*/*/*/*/*/capture.json"), *root.glob("*/*/capture.json")]
                if root.exists() else []):
        try:
            rec = json.loads(cap.read_text())
        except (OSError, ValueError):
            continue
        if lg.alive(rec.get("pid")):
            out.add(rec.get("port"))
    return out


def _guard(md: Model, m: ports.Modem, need: str) -> bool:
    if m.key not in md.ready:
        md.say("Still checking this modem's ports, one moment…")
        return False
    j = md.busy(m)
    if j:
        md.say(f"Busy: {j.what} ({_clock(time.monotonic() - j.started)})")
        return False
    if need and not m.role(need):
        md.say(f"This modem has no {need} port that answered.")
        return False
    return True


def _show(md: Model, item: str) -> None:
    """Bring ``item`` into view for the highlighted modem (top of its column)."""
    md.sel[1] = ITEMS.index(item)
    md.sel[2], md.top2 = 0, 0


def cmd_read(md: Model, m: ports.Modem) -> None:
    if not _guard(md, m, "AT"):
        return
    _show(md, "Details")

    def work(job: Job) -> str:
        s = store.open_session(m)
        store.read_info(m, s, on_progress=lambda done, total, line: setattr(
            job, "last", f"{done} of {total}: {line}"))
        return "Details read and saved"
    md.run_job(m, "Reading modem + SIM details", work)


def cmd_start(md: Model, m: ports.Modem) -> None:
    if not _guard(md, m, "DIAG"):
        return
    if logging_running(m):
        md.say("Already logging. X stops it.")
        return
    opts = [(label, key) for key, (label, _a) in lg.PRESETS.items()]
    s0 = store.find_session(m)
    codes = dict.fromkeys(u.code for _c, us in (session_unknowns(s0) if s0 else [])
                          for u in us)
    opts += [(f"Only {census.plain_name(c)} (0x{c:04X}), for a report", ("one", c))
             for c in codes]

    def picked(preset):
        if preset is None:
            md.say("Cancelled.")
            return
        if isinstance(preset, tuple):
            cmd_one_code(md, m, preset[1])
            return
        try:
            s = store.open_session(m)
            rec = lg.start(m, s, preset)
            _show(md, "Logging")
            md.say(f"Logging started: {rec['label']}.", m)
        except lg.LoggingError as exc:
            md.say(f"Could not start logging: {exc}", m)
    md.prompt = Prompt("pick", f"Log what from {modem_label(m)}?", picked, options=opts,
                       sel=[k for _l, k in opts].index("signalling"))


def cmd_stop(md: Model, m: ports.Modem) -> None:
    """Stop now, with no confirmation. Progress shows the turn-off steps."""
    if not logging_running(m):
        md.say("Not logging.")
        return
    _show(md, "Logging")

    def work(job: Job) -> str:
        s = store.find_session(m)
        cap = (lg.current(s) or {}).get("file")
        res = lg.stop(s, on_line=lambda x: (setattr(job, "last", x), md.log(m, x)))
        head = lg.stop_headline(res)
        return head + check_after_stop(md, m, job, Path(cap) if cap else None)
    md.run_job(m, "Stopping logging, switching the modem's logging back off", work)


def check_after_stop(md: Model, m: ports.Modem, job: Job, cap: Path | None) -> str:
    """Check the capture that just stopped, to notice formats the decoder
    refuses. Returns text to add to the stop's result line; a failed check
    never hides the stop's own result."""
    from diagtui import check
    if cap is None or not cap.is_file() or not cap.stat().st_size:
        return ""
    job.last = "checking the capture"
    try:
        res = check.run(cap, on_line=lambda x: setattr(job, "last", x))
    except Exception as exc:              # the stop worked; say so even if this did not
        md.log(m, f"Capture check failed: {exc}")
        return "; the capture check failed (Enter on the capture retries it)"
    us = census.unknown_versions(res)
    for u in us:
        md.log(m, u.line)
    if not us:
        return ""
    return (f"; {len(us)} kind(s) of record in a format the decoder doesn't know yet "
            "(see the Logging page)")


def cmd_census(md: Model, m: ports.Modem, cap: Path, us: list, fuller: bool = False) -> None:
    """Make the counts-only report(s) for a capture's flagged formats."""
    if not _guard(md, m, ""):
        return
    if logging_running(m) and lg.current(store.find_session(m)).get("file") == str(cap):
        md.say("This capture is still being written. Stop logging (X) first.")
        return

    def work(job: Job) -> str:
        def line(x: str) -> None:
            job.last = x
        reps = census.make_reports(cap, us, cap.parent, fuller, on_line=line)
        for r in reps:
            md.log(m, f"Report saved: {r.path.name}"
                   + (f" (with {' and '.join(r.extras)})" if r.extras else ""))
            for why in r.skipped:
                md.log(m, f"Report: left out {why}")
        if reps:
            show_report(md, reps[0].path)
        names = ", ".join(r.path.name for r in reps)
        return f"Report saved: {names}. Paste its text; never the capture"
    md.run_job(m, "Making a report to share", work)


def show_report(md: Model, path: Path) -> None:
    """The report screen: what to paste, what never to share, then the report."""
    caps = sorted(path.parent.glob("diag-*.hdlc"))
    name = "the capture files (diag-….hdlc)" if len(caps) != 1 else caps[0].name
    lines = census.share_lines(path, name)
    styled = [(ln, HEAD if i == 0 else WARN if ln.startswith(("Do not", "  they hold"))
               else NORMAL) for i, ln in enumerate(lines)]
    md.pager = Pager(f"Report to share · {path.name}", styled,
                     refresh=lambda: census.wrap(styled, md.view[1]))


def cmd_one_code(md: Model, m: ports.Modem, code: int) -> None:
    """Start a capture of one log code, for a report."""
    if not _guard(md, m, "DIAG"):
        return
    if logging_running(m):
        md.say("Already logging. X stops it.")
        return
    name = census.plain_name(code)
    try:
        s = store.open_session(m)
        rec = lg.start(m, s, None, log_code=code, label=f"Only {name} (0x{code:04X})")
        _show(md, "Logging")
        md.say(f"Logging started: {rec['label']}. At about "
               f"{_clock(lg.RADIO_CYCLE_AT_S)} in, turn the radio off and on.", m)
    except lg.LoggingError as exc:
        md.say(f"Could not start logging: {exc}", m)


def _radio_cycle_ready(md: Model, m: ports.Modem) -> bool:
    """Asked before the question and again at the Y: the question does not hold
    the screen, so the capture can end, or another job start, while it is up."""
    if not _guard(md, m, "AT"):
        return False
    if not radio_cycle_offered(m):
        md.say("Turning the radio off and on from here has not been tested on this model.")
        return False
    s = store.find_session(m)
    st = lg.status(s)[0] if s else None
    if not (st and st.one_code and st.running):
        md.say("No capture of one log code is running: nothing was sent to the modem.")
        return False
    return True


def cmd_radio_cycle(md: Model, m: ports.Modem) -> None:
    """Turn the radio off and back on over the AT port, after a Y. It is
    the one action here that changes the modem over AT. The capture keeps running."""
    if not _radio_cycle_ready(md, m):
        return
    port = m.role("AT")

    def note(text: str) -> None:            # a line that cannot be written never
        try:                                # stops the put-back
            md.log(m, text)
        except Exception:
            pass

    def send(ser, cmd: str, timeout: float = 3.0):
        # Logged as it goes, not at the end: if diagtui is killed while the radio
        # is off, activity.log still says what was sent.
        note(f"  sending {cmd}")
        try:
            ok, lines = at.command(ser, cmd, timeout=timeout)
        except Exception as exc:
            note(f"  {cmd}: (port error: {exc})")
            raise
        note(f"  {cmd}: " + " | ".join(lines + (["OK"] if ok else [])))
        return ok, lines

    def work(job: Job) -> str:
        s = store.find_session(m)
        cap = (lg.current(s) or {}).get("file") if s else None
        try:
            ser = ports.open_port(port.node)
        except OSError as exc:              # locked by another program, or gone
            return (f"Radio off and on failed: could not open {port.node} ({exc}). "
                    "Nothing was sent to the modem")
        try:
            res = at.radio_cycle(ser, lg.RADIO_OFF_S, run=send,
                                 on_progress=lambda x: setattr(job, "last", x))
        finally:
            ports.close(ser)
        if res["fix"]:                      # stays on the Logging page while it is true
            md.radio_left_off[m.key] = (cap, f"{datetime.now():%H:%M:%S}  {res['message']}. "
                                        "In diagtui: Ports, Enter on the AT port, Interactive "
                                        "AT terminal.")
        elif res["after"] == "1":           # the modem itself says the radio is on
            md.radio_left_off.pop(m.key, None)
        return res["message"] if res["ok"] else f"Radio off and on failed. {res['message']}"

    def answered(yes) -> None:
        if not yes:
            md.say("Radio left as it is: nothing was sent to the modem.")
        elif _radio_cycle_ready(md, m):
            _show(md, "Logging")            # the progress line is at the top of the page
            md.run_job(m, "Turning the radio off and on", work, hold=True)
    md.prompt = Prompt("confirm", RADIO_CYCLE_ASK, answered)


def cmd_qdb(md: Model, m: ports.Modem) -> None:
    if not _guard(md, m, "DIAG"):
        return
    if logging_running(m):
        md.say("Stop logging first (X): the download uses the same DIAG port.")
        return
    _show(md, "qdb files")

    def work(job: Job) -> str:
        s = store.open_session(m)

        def line(x: str) -> None:
            job.last = x
            md.log(m, x)
        # The screen shows the plain line; activity.log keeps the raw one under it.
        rc = qdb.pull_all(m, s, on_line=line, on_raw=lambda x: md.log(m, f"  raw: {x}"))
        s.update(qdb={**(s.meta().get("qdb") or {}),
                      "at": datetime.now().isoformat(timespec="seconds")})
        return "qdb downloaded" if rc == 0 else f"qdb download failed (exit {rc}); see Activity"
    md.run_job(m, "Downloading the qdb", work)


def cmd_qdb_list(md: Model, m: ports.Modem) -> None:
    if not _guard(md, m, "DIAG"):
        return
    if logging_running(m):
        md.say("Stop logging first (X): listing uses the same DIAG port.")
        return
    _show(md, "Activity")

    def work(job: Job) -> str:
        def line(x: str) -> None:
            job.last = x
            md.log(m, x)
        rc = qdb.list_files(m, on_line=line, on_raw=lambda x: md.log(m, f"  raw: {x}"))
        return "Listed what the modem serves (see Activity)" if rc == 0 else \
            f"Listing failed (exit {rc}); see Activity"
    md.run_job(m, "Asking the modem what files it serves", work)


def cmd_note(md: Model, m: ports.Modem) -> None:
    if m.key not in md.ready:       # its firmware, and so its folder, is not known yet
        md.say("Still checking this modem's ports, one moment…")
        return

    def saved(text):
        if text:
            store.open_session(m).note(text)
            md.say(f"Note saved: {text}", m)
    md.prompt = Prompt("text", "Note:", saved)


COMMANDS = {"R": cmd_read, "S": cmd_start, "X": cmd_stop, "D": cmd_qdb, "N": cmd_note}


def open_port_tools(md: Model, m: ports.Modem, p: ports.Port) -> None:
    """Enter on a port: its tools (filled in by diagtui.porttools once that lands)."""
    if m.key not in md.ready:       # as for a note: where it is filed is not known yet
        md.say("Still checking this modem's ports, one moment…")
        return
    try:
        from diagtui import porttools
    except ImportError:
        md.say(f"Tools for {p.role} ports are coming next.")
        return
    porttools.open_for(md, m, p)


# ── drawing ──────────────────────────────────────────────────────────────────

class TextCanvas:
    """A plain character grid: what tests (and screenshots) read."""

    def __init__(self, w: int = 120, h: int = 35) -> None:
        self.w, self.h = w, h
        self.grid = [[" "] * w for _ in range(h)]

    def text(self, y: int, x: int, s: str, attr: int = NORMAL) -> None:
        if 0 <= y < self.h:
            for i, ch in enumerate(s):
                if 0 <= x + i < self.w:
                    self.grid[y][x + i] = ch

    def dump(self) -> str:
        return "\n".join("".join(r).rstrip() for r in self.grid)


_CTRL = re.compile(r"[\x00-\x1f\x7f]+")


def fit(s: str, w: int) -> str:
    s = _CTRL.sub(" ", s or "")          # a modem reply can carry tabs / CRs
    return (s[: w - 1] + "…") if len(s) > w else s.ljust(w)


def draw(model: Model, cv) -> None:
    model.tick += 1
    model.cursor = None
    W, H = cv.w, cv.h
    for y in range(H):
        cv.text(y, 0, " " * W, NORMAL)
    if W < 80 or H < 20:
        cv.text(0, 0, fit("Make this window at least 80×20.", W), WARN)
        return
    clock = datetime.now().strftime("%H:%M")
    cv.text(0, 0, fit(" diagtui · cellular modem logging", W - 7) + clock.rjust(6) + " ", TITLE)
    if model.pager:
        return draw_pager(model, cv)
    c0, c1 = 29, 18
    c2 = W - c0 - c1 - 4
    x0, x1, x2 = 1, 1 + c0 + 1, 1 + c0 + 1 + c1 + 1
    top, bottom = 1, H - 4
    vis = bottom - top - 1
    lw = min(22, c2 // 2)
    model.view = (lw, c2 - 2, vis)
    m = model.modem
    titles = [" Modems ", f" {m.short_model or m.vendor} " if m else " ",
              f" {model.item} " if m else " "]
    cv.text(top, 0, "╔" + "═" * c0 + "╦" + "═" * c1 + "╦" + "═" * c2 + "╗", NORMAL)
    for x, t, cw in ((x0, titles[0], c0), (x1, titles[1], c1), (x2, titles[2], c2)):
        cv.text(top, x + 1, fit(t, min(len(t), cw - 2)), HEAD)
    for y in range(top + 1, bottom):
        for x in (0, x1 - 1, x2 - 1, W - 1):
            cv.text(y, x, "║", NORMAL)
    cv.text(bottom, 0, "╠" + "═" * c0 + "╩" + "═" * c1 + "╩" + "═" * c2 + "╣", NORMAL)
    cv.text(bottom + 1, 0, "║", NORMAL)
    cv.text(bottom + 1, W - 1, "║", NORMAL)
    cv.text(bottom + 2, 0, "╚" + "═" * (W - 2) + "╝", NORMAL)

    def bar(col: int, y: int, x: int, w: int, text: str, style: int, selected: bool) -> None:
        if selected and model.col == col:
            model.cursor = (y, x)               # where a chooser opens (draw_prompt)
            cv.text(y, x, fit("►" + text, w), BAR)
        elif selected:
            cv.text(y, x, fit("►" + text, w), BAR_DIM)
        else:
            cv.text(y, x, fit(" " + text, w), style)

    # column 0: modems
    if not model.modems:
        cv.text(top + 1, x0, fit(" No modem found.", c0), WARN)
        cv.text(top + 2, x0, fit(" Plug one in, then F5.", c0), DIM)
    for i, mm in enumerate(model.modems[:vis]):
        j = model.busy(mm)
        if j:
            st, sty = f"{SPIN[model.tick % 4]} {_clock(time.monotonic() - j.started)}", WARN
        elif mm.key not in model.ready:
            st, sty = "checking", DIM
        elif logging_running(mm):
            st, sty = "LOGGING", OK
        else:
            st, sty = "ready", OK
        label = fit(modem_label(mm), c0 - 11) + " " + st.rjust(8)
        bar(0, top + 1 + i, x0, c0, label, sty if i != model.sel[0] else NORMAL, i == model.sel[0])
    # column 1: what the modem has
    if m is not None:
        for i, it in enumerate(ITEMS):
            badge, bsty = model.item_badge(m, it)
            label = fit(it, c1 - 9) + badge.rjust(7)
            bar(1, top + 1 + i, x1, c1, label, NORMAL, i == model.sel[1])
        # column 2: actions + data, scrolling with the cursor
        lines = model.lines()
        model.sel[2] = min(model.sel[2], max(0, len(lines) - 1))
        model.top2 = min(model.top2, max(0, len(lines) - vis))
        model._scroll_to_cursor()
        for i, ln in enumerate(lines[model.top2: model.top2 + vis]):
            idx = model.top2 + i
            r = ln.row
            if r.is_action:
                text, sty = ln.left, ACTION
            elif ln.right is not None:
                text, sty = fit(ln.left, lw) + " " + ln.right, r.style
            else:
                text, sty = ln.left, r.style
            bar(2, top + 1 + i, x2, c2, text, sty, model.col == 2 and idx == model.sel[2])
        above, below = model.top2, max(0, len(lines) - model.top2 - vis)
        if above:
            cv.text(top, x2 + c2 - 14, f" ▲ {above} more ", DIM)
        if below:
            cv.text(bottom, x2 + c2 - 14, f" ▼ {below} more ", DIM)
    # status line: a running job on the highlighted modem shows its progress here
    msg = model.message
    j = model.busy(m) if m else None
    if j:
        msg = f"{SPIN[model.tick % 4]} {j.what}… {_clock(time.monotonic() - j.started)}" + \
              (f"   {j.last}" if j.last else "")
    cv.text(bottom + 1, 2, fit(msg, W - 4), WARN if j else NORMAL)
    draw_legend(model, cv)
    if model.prompt:
        draw_prompt(model, cv)


def draw_legend(model: Model, cv) -> None:
    x, y = 0, cv.h - 1
    cv.text(y, 0, " " * cv.w, NORMAL)
    for k, label in model.legend():
        if x + len(k) + len(label) + 3 > cv.w:
            break
        cv.text(y, x, k, KEY)
        cv.text(y, x + len(k), " " + label + "  ", NORMAL)
        x += len(k) + len(label) + 3


def draw_prompt(model: Model, cv) -> None:
    p = model.prompt
    W, H = cv.w, cv.h
    if p.kind in ("confirm", "text"):     # on the status line, DOS style
        shown = p.text + (" " + p.value + "_" if p.kind == "text" else "")
        cv.text(H - 3, 2, fit(shown, W - 4), WARN)
        return
    w = min(W - 2, max(len(p.text), *(len(lbl) for lbl, _ in p.options)) + 6)
    h = len(p.options) + 4
    if model.cursor and not model.pager:
        # Open next to the cursor: under the focused row, or above it when the
        # box would run into the status line; never past the right edge.
        cy, cx = model.cursor
        x = max(0, min(cx, W - w))
        y = cy + 1 if cy + 1 + h <= H - 3 else max(1, cy - h)
    else:
        x, y = (W - w) // 2, (H - h) // 2
    cv.text(y, x, "╔" + "═" * (w - 2) + "╗", HEAD)
    cv.text(y + 1, x, "║" + fit(" " + p.text, w - 2) + "║", HEAD)
    cv.text(y + 2, x, "╟" + "─" * (w - 2) + "╢", HEAD)
    for i, (lbl, _v) in enumerate(p.options):
        cv.text(y + 3 + i, x, "║", HEAD)
        cv.text(y + 3 + i, x + 1, fit(("►" if i == p.sel else " ") + lbl, w - 2),
                BAR if i == p.sel else NORMAL)
        cv.text(y + 3 + i, x + w - 1, "║", HEAD)
    cv.text(y + h - 1, x, "╚" + "═" * (w - 2) + "╝", HEAD)


def draw_pager(model: Model, cv) -> None:
    pg, W, H = model.pager, cv.w, cv.h
    model.view = (22, W - 4, H - 4)
    if pg.refresh:
        pg.lines = pg.refresh()
    cv.text(1, 0, "╔" + "═" * (W - 2) + "╗", NORMAL)
    cv.text(1, 2, f" {pg.title} ", HEAD)
    body = H - 4
    for i in range(body):
        cv.text(2 + i, 0, "║", NORMAL)
        cv.text(2 + i, W - 1, "║", NORMAL)
        j = pg.top + i
        if j < len(pg.lines):
            ln = pg.lines[j]
            text, sty = (ln if isinstance(ln, tuple) else (ln, NORMAL))
            cv.text(2 + i, 2, fit(text, W - 4), sty)
    end = min(len(pg.lines), pg.top + body)
    cv.text(H - 2, 0, "╚" + "═" * (W - 2) + "╝", NORMAL)
    if len(pg.lines) > body:
        cv.text(H - 2, W - 24, f" lines {pg.top + 1}-{end} of {len(pg.lines)} ", DIM)
    draw_legend(model, cv)
    if model.prompt:
        draw_prompt(model, cv)


# ── resume ───────────────────────────────────────────────────────────────────

def _state_file() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "diagtui-app" / "ui.json"


def save_place(model: Model) -> None:
    m = model.modem
    try:
        p = _state_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"modem": m.key if m else None, "item": model.item,
                                 "col": model.col, "sel2": model.sel[2], "top2": model.top2}))
    except OSError:
        pass


def restore_place(model: Model) -> None:
    try:
        st = json.loads(_state_file().read_text())
    except (OSError, ValueError):
        return
    keys = [m.key for m in model.modems]
    if st.get("modem") in keys:
        model.sel[0] = keys.index(st["modem"])
    if st.get("item") in ITEMS:
        model.sel[1] = ITEMS.index(st["item"])
    model.col = min(int(st.get("col") or 0), 2)
    model.sel[2], model.top2 = int(st.get("sel2") or 0), int(st.get("top2") or 0)
