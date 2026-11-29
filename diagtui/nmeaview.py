"""Live GPS status from a modem's NMEA port, gpsd-style. Read-only: nothing is sent.

Fix (time, position, altitude, speed, DOP), a satellite table per constellation,
and the latest raw sentences. Every sentence is saved to ``nmea-<time>.log`` in
the session folder. Esc closes the port.
"""
from __future__ import annotations

import threading
import time
from collections import deque

import serial

from diagmunge import ports

from diagtui import store, ui

#: How to switch GPS on, by vendor, shown when the port is silent (the user runs it
#: from the AT terminal: diagtui does not change modem state on its own).
GPS_ON = {"SIMCom": "AT+CGPS=1", "Quectel": "AT+QGPS=1", "Telit": "AT$GPSP=1"}


def open_view(md, m, p, nmea) -> None:
    try:
        ser = ports.open_port(p.node, timeout=0.3)
    except (serial.SerialException, OSError) as exc:
        md.say(f"Could not open {p.node}: {exc}")
        return
    s = store.open_session(m)
    log = open(s.folder / f"nmea-{store.now_stamp()}.log", "ab")
    parser = nmea.Nmea()
    raw: deque = deque(maxlen=200)
    st = {"open": True, "bytes": 0, "t0": time.monotonic(), "err": None}

    def reader():
        while st["open"]:
            try:
                chunk = ser.read(1024)
            except Exception as exc:  # noqa: BLE001 — never let a thread print over the screen
                if st["open"]:        # after Esc, a failing read is the close, not news
                    st["err"] = str(exc)
                return
            if not chunk:
                continue
            st["bytes"] += len(chunk)
            log.write(chunk)
            log.flush()
            parser.feed_bytes(chunk)
            for ln in chunk.decode(errors="replace").splitlines():
                if ln.strip():
                    raw.append(ln.strip())
    rd = threading.Thread(target=reader, daemon=True)
    rd.start()
    s.activity(f"GPS status view opened on {p.node}")

    def refresh():
        f = parser.fix
        el = time.monotonic() - st["t0"]
        L = [(f"Listening on {p.node} for {int(el)} s · {st['bytes']:,} bytes · "
              f"{parser.good} good sentences · {parser.bad_checksum} bad checksum", ui.DIM)]
        if st["err"]:
            L.append((f"Port error: {st['err']}", ui.BAD))
        if not parser.good:
            L.append(("", ui.NORMAL))
            L.append(("No NMEA yet. The GPS is probably off.", ui.WARN))
            cmd = GPS_ON.get(m.vendor)
            if cmd:
                L.append((f"To switch it on, send {cmd} from this modem's AT terminal "
                          "(Ports → AT → Interactive AT terminal).", ui.DIM))
            return L
        L.append(("", ui.NORMAL))
        fix = "NO FIX" if not f.has_fix else f"{f.mode_name}  ({f.quality_name})"
        L.append((f"Fix        {fix}", ui.OK if f.has_fix else ui.WARN))
        when = f"{f.date or ''} {f.time or ''}".strip()
        L.append((f"Time (UTC) {when or '-'}", ui.NORMAL))
        if f.lat is not None and f.lon is not None:
            L.append((f"Position   {f.lat:.6f}, {f.lon:.6f}", ui.NORMAL))
        L.append((f"Altitude   {'-' if f.alt is None else f'{f.alt:.1f} m'}      "
                  f"Speed {'-' if f.speed_mps is None else f'{f.speed_mps:.1f} m/s'}      "
                  f"Course {'-' if f.course is None else f'{f.course:.0f}°'}", ui.NORMAL))
        L.append((f"DOP        H {f.hdop or '-'}   P {f.pdop or '-'}   V {f.vdop or '-'}      "
                  f"satellites used {f.sats_used if f.sats_used is not None else '-'}", ui.NORMAL))
        L.append(("", ui.NORMAL))
        counts = parser.counts()
        L.append(("Constellation   in view   used", ui.HEAD))
        for c, (inview, used) in sorted(counts.items()):
            L.append((f"{c:<15} {inview:>7}   {used:>4}", ui.NORMAL))
        L.append(("", ui.NORMAL))
        L.append(("Sat  System      PRN   Elev   Azim   SNR   Used", ui.HEAD))
        for sat in sorted(parser.satellites(), key=lambda x: (not x.used, -(x.snr or 0))):
            snr = sat.snr
            bar = "█" * int((snr or 0) / 5)
            L.append((f"     {sat.constellation:<10} {sat.prn:>4}   "
                      f"{'-' if sat.elevation is None else sat.elevation:>4}   "
                      f"{'-' if sat.azimuth is None else sat.azimuth:>4}   "
                      f"{'-' if snr is None else snr:>3}   {'yes' if sat.used else '   '}  {bar}",
                      ui.OK if sat.used else ui.NORMAL))
        L.append(("", ui.NORMAL))
        L.append(("Latest sentences", ui.HEAD))
        L += [(x, ui.DIM) for x in list(raw)[-8:]]
        return L

    pg = ui.Pager(f"GPS status · {p.node} · {ui.modem_label(m)}", [])
    pg.refresh = refresh

    def keys(k: str) -> bool:
        if k in ("ESC", "LEFT"):
            st["open"] = False
            rd.join(timeout=2.0)      # the reader also writes the log: stop it first
            try:
                ports.close(ser)
            finally:
                log.close()
            md.pager = None
            return True
        return False
    pg.keys = keys
    md.pager = pg
