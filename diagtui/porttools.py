"""Tools behind Enter on a port (Ports column): one DOS-style menu per port role.

  AT       Quick modem ID · Enumerate every AT command · Interactive AT terminal
  NMEA     Live GPS status (fix, satellites, raw sentences)
  DIAG     Version + build info · Start logging · Download the qdb
  unknown  What we know · try AT at other speeds · try DIAG longer · listen + hex dump
  QMI/MBIM/ADB  what the port is, and the matching host tool if installed

Everything a tool reads or sends is saved in the session folder.
"""
from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
import threading
import time
from datetime import datetime

import serial

from diagmunge import at, ports

from diagtui import store
from diagtui import ui

# A command whose NAME looks like it changes or resets the modem is never queried,
# not even with =? or ?. Test (=?) and read (?) forms are reads by the spec, but
# vendor firmware does not always honour that, and an enumeration sweeps hundreds.
RISKY = re.compile(r"RESET|REBOOT|RESTART|POWER|PWRDN|POWD|PWROFF|CPOF|FACTORY|FLASH|FWUPD|UPDATE|"
                   r"DOWNLOAD|ERASE|FORMAT|DEFAULT|RESTORE|DELETE|DEL\b|WRITE|BOOT|EDL|"
                   r"QDOWNLOAD|SHUTDOWN|&F|&W|Z$", re.I)


def open_for(md: "ui.Model", m: ports.Modem, p: ports.Port) -> None:
    role = p.role
    if ports.is_at(role):
        opts = [("Quick modem ID", "id"), ("Enumerate every AT command (slow, saved)", "enum"),
                ("Interactive AT terminal", "term")]
        handlers = {"id": lambda: at_quick_id(md, m, p), "enum": lambda: at_enumerate(md, m, p),
                    "term": lambda: at_terminal(md, m, p)}
    elif role == "NMEA":
        return nmea_view(md, m, p)
    elif role == "DIAG":
        opts = [("Version + build info", "ver"), ("Start logging…", "log"),
                ("Download the qdb", "qdb")]
        handlers = {"ver": lambda: diag_version(md, m, p), "log": lambda: ui.cmd_start(md, m),
                    "qdb": lambda: ui.cmd_qdb(md, m)}
    elif role == "?":
        opts = [("What we know about this port", "about"),
                ("Try AT at other speeds", "bauds"), ("Try DIAG with a longer wait", "diag"),
                ("Listen 10 s and show what it sends (hex)", "listen")]
        handlers = {"about": lambda: unknown_about(md, m, p),
                    "bauds": lambda: unknown_try(md, m, p, "bauds"),
                    "diag": lambda: unknown_try(md, m, p, "diag"),
                    "listen": lambda: unknown_try(md, m, p, "listen")}
    else:
        return other_port(md, m, p)
    title = f"{p.node or 'port'} · {role if role != '?' else 'unknown'} · {ui.modem_label(m)}"
    md.prompt = ui.Prompt("pick", title, lambda v: v and handlers[v](), options=opts)


def _session(m: ports.Modem) -> store.Session:
    return store.open_session(m)


def _busy_with_logging(md, m, p) -> bool:
    if p.role == "DIAG" or p.node in ui.lg_busy_ports():
        if ui.logging_running(m):
            md.say("Logging is using this port. Stop logging (X) first.")
            return True
    return False


# ── AT ───────────────────────────────────────────────────────────────────────

QUICK = ["ATI", "AT+CGMI", "AT+CGMM", "AT+CGMR", "AT+CGSN", "AT+CPIN?", "AT+CIMI",
         "AT+CFUN?", "AT+COPS?"]


def at_quick_id(md, m, p) -> None:
    def work(job: ui.Job) -> str:
        lines = [(f"Quick modem ID over {p.node}", ui.HEAD), ("", ui.NORMAL)]
        ser = ports.open_port(p.node)
        try:
            for cmd in QUICK:
                job.last = cmd
                ok, out = at.command(ser, cmd)
                lines.append((f"{cmd:<12} " + (" | ".join(out) if out else "OK"),
                              ui.NORMAL if ok else ui.DIM))
        finally:
            ports.close(ser)
        _session(m).activity(f"quick ID over {p.node}")
        md.pager = ui.Pager(f"Quick modem ID · {ui.modem_label(m)}", lines)
        return "Quick ID read"
    md.run_job(m, f"Quick ID over {p.node}", work)


def parse_clac(lines: list[str]) -> list[str]:
    out, seen = [], set()
    for ln in lines:
        for tok in ln.replace(",", " ").split():
            tok = tok.strip()
            if not tok or tok in ("OK", "+CLAC:"):
                continue
            cmd = tok if tok.upper().startswith("AT") else "AT" + tok
            if cmd.upper() not in seen and re.match(r"^AT[+!#$%^&*@]?[A-Za-z0-9_&+!#$%^@*.-]+$", cmd):
                seen.add(cmd.upper())
                out.append(cmd)
    return out


def at_enumerate(md, m, p) -> None:
    def work(job: ui.Job) -> str:
        s = _session(m)
        stamp = store.now_stamp()
        out_json = s.folder / f"at-commands-{stamp}.json"
        ser = ports.open_port(p.node)
        results = []
        try:
            job.last = "AT+CLAC (asking for the command list)"
            ok, lines = at.command(ser, "AT+CLAC", timeout=10)
            cmds = parse_clac(lines) if ok else []
            if not cmds:
                return "This firmware did not list its commands (AT+CLAC failed)"
            for i, cmd in enumerate(cmds, 1):
                job.last = f"{i} of {len(cmds)}: {cmd}"
                rec = {"cmd": cmd}
                extended = len(cmd) > 3 and cmd[2] in "+!#$%^&*@"
                if RISKY.search(cmd[2:]) or not extended:
                    rec["skipped"] = "basic command" if not extended else "name looks risky"
                else:
                    for form in ("=?", "?"):
                        okf, outf = at.command(ser, cmd + form, timeout=1.5)
                        rec[form] = {"ok": okf, "lines": outf}
                results.append(rec)
                if i % 25 == 0:
                    store.write_json(out_json, {"port": p.node, "partial": True,
                                                "commands": results})
        finally:
            ports.close(ser)
        store.write_json(out_json, {"port": p.node, "firmware": m.firmware, "commands": results})
        answered = sum(1 for r in results if any((r.get(f) or {}).get("ok") for f in ("=?", "?")))
        skipped = sum(1 for r in results if "skipped" in r)
        lines = [(f"{len(results)} commands listed · {answered} answered a test or read form · "
                  f"{skipped} skipped (basic or risky)", ui.HEAD), (f"saved {out_json.name}", ui.DIM),
                 ("", ui.NORMAL)]
        for r in results:
            if "skipped" in r:
                lines.append((f"{r['cmd']:<22} skipped: {r['skipped']}", ui.DIM))
                continue
            t, rd = r.get("=?") or {}, r.get("?") or {}
            lines.append((f"{r['cmd']:<22} =? {' | '.join(t.get('lines') or []) if t.get('ok') else '-'}",
                          ui.NORMAL if t.get("ok") else ui.DIM))
            if rd.get("ok"):
                lines.append((f"{'':<22}  ? {' | '.join(rd.get('lines') or [])}", ui.NORMAL))
        md.pager = ui.Pager(f"AT commands · {ui.modem_label(m)} · {m.firmware}", lines)
        s.activity(f"AT enumeration: {len(results)} commands → {out_json.name}")
        return f"AT enumeration done: {len(results)} commands, saved {out_json.name}"
    md.run_job(m, f"Enumerating AT commands on {p.node}", work)


def at_terminal(md, m, p) -> None:
    """Full-screen AT terminal: type, Enter sends, ↑↓ recall, PgUp/PgDn scroll, Esc leaves."""
    try:
        ser = ports.open_port(p.node, timeout=0.1)
    except (serial.SerialException, OSError) as exc:
        md.say(f"Could not open {p.node}: {exc}")
        return
    s = _session(m)
    log = open(s.folder / f"at-terminal-{store.now_stamp()}.log", "a")
    st = {"lines": [(f"AT terminal on {p.node} ({ui.modem_label(m)}). Esc leaves. "
                     "Everything is saved in the session folder.", ui.DIM)],
          "input": "", "hist": [], "hpos": 0, "open": True, "follow": True}
    lock = threading.Lock()

    def add(text, sty=ui.NORMAL):
        stamp = datetime.now().strftime("%H:%M:%S")
        with lock:
            st["lines"].append((f"{stamp}  {text}", sty))
        log.write(f"{stamp}  {text}\n")
        log.flush()

    def reader():
        buf = b""
        while st["open"]:
            try:
                buf += ser.read(512)
            except Exception as exc:  # noqa: BLE001 — never let a thread print over the screen
                if st["open"]:        # after Esc, a failing read is the close, not news
                    add(f"port error: {exc}", ui.BAD)
                return
            while b"\n" in buf:
                ln, buf = buf.split(b"\n", 1)
                t = ln.decode(errors="replace").strip()
                if t:
                    add(f"<<< {t}", ui.OK if t == "OK" else ui.BAD if "ERROR" in t else ui.NORMAL)
    rd = threading.Thread(target=reader, daemon=True)
    rd.start()

    pg = ui.Pager(f"AT terminal · {p.node} · {ui.modem_label(m)}", [])
    pg.legend = [("Enter", "Send"), ("↑↓", "History")]

    def refresh():
        with lock:
            lines = list(st["lines"])
        body = max(1, md.view[2] - 1)
        if st["follow"]:
            pg.top = max(0, len(lines) - body)
        return lines[: pg.top + body] + [(f"AT> {st['input']}_", ui.WARN)] \
            if st["follow"] else lines + [(f"AT> {st['input']}_", ui.WARN)]
    pg.refresh = refresh

    def keys(k: str) -> bool:
        if k == "ESC":
            st["open"] = False
            rd.join(timeout=2.0)      # let a read in progress finish before closing
            ports.close(ser)
            log.close()
            md.pager = None
            return True
        if k == "ENTER":
            cmd = st["input"].strip()
            if cmd:
                add(f">>> {cmd}", ui.HEAD)
                try:
                    ser.write((cmd + "\r").encode())
                except (serial.SerialException, OSError) as exc:
                    add(f"send failed: {exc}", ui.BAD)
                st["hist"].append(cmd)
            st["input"], st["hpos"], st["follow"] = "", len(st["hist"]), True
            return True
        if k == "UP" and st["hist"]:
            st["hpos"] = max(0, st["hpos"] - 1)
            st["input"] = st["hist"][st["hpos"]]
            return True
        if k == "DOWN" and st["hist"]:
            st["hpos"] = min(len(st["hist"]), st["hpos"] + 1)
            st["input"] = st["hist"][st["hpos"]] if st["hpos"] < len(st["hist"]) else ""
            return True
        if k in ("PGUP", "PGDN"):
            st["follow"] = k == "PGDN" and pg.top + md.view[2] >= len(st["lines"])
            return False                       # let the pager page
        if k == "BS":
            st["input"] = st["input"][:-1]
            return True
        if len(k) == 1 and k.isprintable():
            st["input"] += k
            return True
        return True
    pg.keys = keys
    md.pager = pg


# ── DIAG ─────────────────────────────────────────────────────────────────────

DIAG_VERNO = 0x00          # version info: compile date/time, release dir
DIAG_EXT_BUILD_ID = 0x7C   # extended build id: mobile model + build string


def _diag(ser, opcode: int, timeout: float) -> bytes | None:
    """The reply to one DIAG request, opcode byte first; None if refused or silent."""
    r = ports.diag_request(ser, opcode, timeout=timeout)
    return bytes([r[0]]) + r[1] if r and r[0] == opcode else None


def decode_verno(payload: bytes) -> list[tuple[str, str]]:
    """DIAG version info (cmd 0x00): compile date/time, release date/time, version dir."""
    b = payload[1:]
    def txt(x):
        return x.decode("ascii", "replace").strip("\x00 ")
    out = []
    if len(b) >= 11:
        out.append(("Compiled", f"{txt(b[0:11])} {txt(b[11:19])}"))
    if len(b) >= 30:
        out.append(("Released", f"{txt(b[19:30])} {txt(b[30:38])}"))
    if len(b) >= 46:
        out.append(("Version directory", txt(b[38:46])))
    return out


def decode_ext_build(payload: bytes) -> list[tuple[str, str]]:
    """Extended build ID (cmd 0x7C): msm hw version, mobile model id, build id + model string."""
    if len(payload) < 12:
        return []
    msm, model = struct.unpack_from("<II", payload, 4)
    strings = [x.decode("ascii", "replace") for x in payload[12:].split(b"\x00") if x]
    out = [("MSM hardware version", f"0x{msm:08X}"), ("Mobile model id", str(model))]
    if strings:
        out.append(("Build", strings[0]))
    if len(strings) > 1:
        out.append(("Model string", strings[1]))
    return out


def diag_version(md, m, p) -> None:
    if _busy_with_logging(md, m, p):
        return

    def work(job: ui.Job) -> str:
        ser = ports.open_port(p.node)
        try:
            job.last = "version info (0x00)"
            v = _diag(ser, DIAG_VERNO, timeout=4)
            job.last = "extended build id (0x7C)"
            b = _diag(ser, DIAG_EXT_BUILD_ID, timeout=4)
        finally:
            ports.close(ser)
        rows = decode_verno(v) if v else [("Version info", "no answer")]
        rows += decode_ext_build(b) if b else [("Extended build id", "no answer")]
        lines = [(f"DIAG on {p.node}", ui.HEAD), ("", ui.NORMAL)]
        lines += [(f"{a:<22} {c}", ui.NORMAL) for a, c in rows]
        _session(m).activity("DIAG version: " + "; ".join(f"{a}={c}" for a, c in rows))
        md.pager = ui.Pager(f"DIAG version · {ui.modem_label(m)}", lines)
        return "DIAG version read"
    md.run_job(m, f"Asking DIAG on {p.node} for its version", work)


# ── unknown ports ────────────────────────────────────────────────────────────

def _about_lines(m, p) -> list:
    return [(f"{p.node}", ui.HEAD), ("", ui.NORMAL),
            (f"{'USB interface':<22} {p.interface}", ui.NORMAL),
            (f"{'Interface class':<22} {p.usb_class}  (class/subclass/protocol)", ui.NORMAL),
            (f"{'Kernel driver':<22} {p.driver or '-'}", ui.NORMAL),
            (f"{'Probe result':<22} {p.how or 'no answer to AT, DIAG or NMEA'}", ui.NORMAL),
            ("", ui.NORMAL),
            ("Vendor-specific class ff/ff/xx ports are often a second AT port, a GNSS or", ui.DIM),
            ("NMEA port that stays quiet until GPS is on, a vendor trace port, or a port", ui.DIM),
            ("the firmware leaves unused. The tries below look for each.", ui.DIM)]


def unknown_about(md, m, p) -> None:
    md.pager = ui.Pager(f"Unknown port · {p.node}", _about_lines(m, p))


def unknown_try(md, m, p, what: str) -> None:
    def work(job: ui.Job) -> str:
        lines = _about_lines(m, p) + [("", ui.NORMAL)]
        if what == "bauds":
            for baud in (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600):
                job.last = f"AT at {baud}"
                if ports.closing(p.node):      # the last try was not read; reopening would hang
                    lines.append(("The port does not read what is sent, so the other "
                                  "speeds were skipped.", ui.DIM))
                    break
                try:
                    ser = ports.open_port(p.node, baud=baud)
                    ok, out = at.command(ser, "AT", timeout=1.0)
                    gone = ports.close(ser) != "plain"
                except (serial.SerialException, OSError) as exc:
                    ok, out, gone = False, [str(exc)], False
                if gone and not ok:
                    out = ["did not read what was sent"]
                lines.append((f"AT at {baud:>7}: " + ("OK, this is an AT port" if ok
                                                      else " | ".join(out)[:80]),
                              ui.OK if ok else ui.DIM))
                if ok:
                    p.role, p.how = "AT", f"answered AT at {baud}"
                    break
        elif what == "diag":
            job.last = "DIAG version request, 8 s wait"
            ser = ports.open_port(p.node)
            r = ports.diag_request(ser, DIAG_VERNO, timeout=8)
            ports.close(ser)
            lines.append(("DIAG: " + ("answered, this is a DIAG port" if r else "no answer in 8 s"),
                          ui.OK if r else ui.DIM))
            if r:
                p.role, p.how = "DIAG", "answered DIAG on a long wait"
        else:
            job.last = "listening for 10 s"
            ser = ports.open_port(p.node, timeout=0.5)
            data, end = b"", time.monotonic() + 10
            while time.monotonic() < end and len(data) < 65536:
                data += ser.read(4096)
            ports.close(ser)
            lines.append((f"Heard {len(data)} bytes in 10 s.", ui.HEAD))
            if b"$G" in data:
                lines.append(("It sends NMEA: this is a GPS port.", ui.OK))
                p.role, p.how = "NMEA", "heard NMEA"
            elif data.count(b"\x7e") > 2:
                lines.append(("It sends 0x7E-framed data: likely DIAG.", ui.OK))
            for off in range(0, min(len(data), 1024), 16):
                chunk = data[off:off + 16]
                lines.append((f"{off:04x}  {chunk.hex(' '):<48}  "
                              + "".join(chr(c) if 32 <= c < 127 else "." for c in chunk),
                              ui.NORMAL))
        _session(m).activity(f"unknown port {p.node}: tried {what}")
        md.pager = ui.Pager(f"Unknown port · {p.node}", lines)
        return f"Tried {what} on {p.node}"
    md.run_job(m, f"Investigating {p.node}", work)


# ── QMI / MBIM / ADB ─────────────────────────────────────────────────────────

def other_port(md, m, p) -> None:
    lines = [(f"{p.node or '(USB interface, no device node)'} · {p.role}", ui.HEAD), ("", ui.NORMAL),
             (f"{'USB interface':<22} {p.interface}", ui.NORMAL),
             (f"{'Interface class':<22} {p.usb_class}", ui.NORMAL),
             (f"{'Kernel driver':<22} {p.driver or '-'}", ui.NORMAL), ("", ui.NORMAL)]
    tool = {"QMI": "qmicli", "MBIM": "mbimcli", "ADB": "adb"}.get(p.role)
    if tool and shutil.which(tool):
        if p.role == "ADB":
            r = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True, timeout=10)
            lines += [("adb devices -l", ui.HEAD)] + [(x, ui.NORMAL) for x in r.stdout.splitlines()]
        else:
            args = (["qmicli", "-d", p.node, "-p", "--dms-get-ids"] if p.role == "QMI"
                    else ["mbimcli", "-d", p.node, "-p", "--query-device-caps"])
            try:
                r = subprocess.run(args, capture_output=True, text=True, timeout=15)
                lines += [(" ".join(args), ui.HEAD)] + [(x, ui.NORMAL) for x in
                                                       (r.stdout + r.stderr).splitlines()]
            except subprocess.TimeoutExpired:
                lines.append((f"{tool} timed out", ui.WARN))
    elif tool:
        lines.append((f"Install {tool} to query this port from here.", ui.DIM))
    md.pager = ui.Pager(f"{p.role} port · {ui.modem_label(m)}", lines)


# ── NMEA ─────────────────────────────────────────────────────────────────────

def nmea_view(md, m, p) -> None:
    try:
        from diaggrok import nmea   # the one NMEA parser, a support package
    except ImportError:
        md.say("The GPS status screen needs the diaggrok support package.")
        return
    from diagtui import nmeaview
    nmeaview.open_view(md, m, p, nmea)
