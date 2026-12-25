"""diagtui entry point: the curses screen loop around ``diagtui.ui``.

    apps/diagtui/run.sh [--resume]

Keyboard only. Mouse reporting is never turned on.
"""
from __future__ import annotations

import argparse
import curses
import os
import signal
import threading

from diagtui import store, ui

KEYMAP = {
    curses.KEY_UP: "UP", curses.KEY_DOWN: "DOWN", curses.KEY_LEFT: "LEFT",
    curses.KEY_RIGHT: "RIGHT", curses.KEY_ENTER: "ENTER", 10: "ENTER", 13: "ENTER",
    27: "ESC", curses.KEY_PPAGE: "PGUP", curses.KEY_NPAGE: "PGDN",
    curses.KEY_F1: "F1", curses.KEY_F5: "F5",
    curses.KEY_BACKSPACE: "BS", 127: "BS", 8: "BS",
    # windows-curses: the keypad's Enter is its own key code
    **({curses.PADENTER: "ENTER"} if hasattr(curses, "PADENTER") else {}),
}


class CursesCanvas:
    def __init__(self, scr) -> None:
        self.scr = scr
        self.h, self.w = scr.getmaxyx()

    def text(self, y: int, x: int, s: str, attr: int = ui.NORMAL) -> None:
        if not (0 <= y < self.h) or x >= self.w:
            return
        s = s[: self.w - x]
        if y == self.h - 1 and x + len(s) >= self.w:   # curses cannot write the last cell
            s = s[: self.w - x - 1]
        try:
            self.scr.addstr(y, x, s, curses.color_pair(attr) | STYLE.get(attr, 0))
        except curses.error:
            pass


STYLE: dict[int, int] = {}


def _colours() -> None:
    curses.start_color()
    B, K, W, C, Y, G, R = (curses.COLOR_BLUE, curses.COLOR_BLACK, curses.COLOR_WHITE,
                           curses.COLOR_CYAN, curses.COLOR_YELLOW, curses.COLOR_GREEN,
                           curses.COLOR_RED)
    # Dark: black background, grey text, a dark-blue highlight bar, amber/cyan accents.
    pairs = {ui.NORMAL: (W, K), ui.BAR: (W, B), ui.TITLE: (C, K), ui.HEAD: (Y, K),
             ui.OK: (G, K), ui.WARN: (Y, K), ui.BAD: (R, K), ui.DIM: (C, K),
             ui.KEY: (Y, K), ui.BAR_DIM: (C, K), ui.ACTION: (C, K)}
    for n, (fg, bg) in pairs.items():
        curses.init_pair(n, fg, bg)
    STYLE.update({ui.BAR: curses.A_BOLD, ui.TITLE: curses.A_BOLD, ui.KEY: curses.A_BOLD,
                  ui.OK: curses.A_BOLD, ui.BAD: curses.A_BOLD, ui.ACTION: curses.A_BOLD})


def run(scr, resume: bool) -> None:
    curses.curs_set(0)
    curses.mousemask(0)
    _colours()
    scr.bkgd(" ", curses.color_pair(ui.NORMAL))
    scr.timeout(250)
    model = ui.Model()
    model.notice = store.migrate()      # an earlier build's folders, moved once
    model.rescan()
    if resume:
        ui.restore_place(model)
    stop = {"now": False}
    # A closed terminal (SIGHUP) ends the loop as SIGTERM does. Its own action is
    # to kill the process at once, radio off or not.
    for sig in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if sig is not None:
            signal.signal(sig, lambda *a: stop.update(now=True))
    while not (model.quit or stop["now"]):
        model.disk_guard()
        scr.erase()
        ui.draw(model, CursesCanvas(scr))
        scr.refresh()
        try:
            ch = scr.get_wch()
        except curses.error:
            continue
        if ch == curses.KEY_RESIZE:
            continue
        k = KEYMAP.get(ch) if isinstance(ch, int) else KEYMAP.get(ord(ch)) if len(ch) == 1 and ord(ch) in KEYMAP else ch
        if k is None:
            continue
        model.key(k)
        ui.save_place(model)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="diagtui")
    ap.add_argument("--resume", action="store_true", help="reopen the modem and item you were on")
    a = ap.parse_args(argv)
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(run, a.resume)
    finally:
        # A job that changes a modem and puts it back runs on a thread that is not
        # a daemon, so the interpreter does not exit until it is done. Say so.
        if any(not t.daemon for t in threading.enumerate() if t is not threading.current_thread()):
            try:
                print("Finishing the job that was running: it puts the modem back as it "
                      "was. diagtui exits when it is done.", flush=True)
            except OSError:                 # the terminal has gone
                pass
    return 0
