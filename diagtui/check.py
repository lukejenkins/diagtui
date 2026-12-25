"""Check a finished capture: did it work, what flowed, which (code, version) pairs decode.

Three readings, all saved next to the capture as ``<capture>.check.json``:
  * capture_stats.scan_file   frames, bad CRCs, per-type / per-code / per-event counts
  * the diaggulp log       what was armed, and whether each plane was turned back
                           off (and verified) when logging stopped
  * diaggrok.coverage.check   per (log code, version): parser or not
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from diaggrok import capture_stats, coverage


def diaggulp_log(capture: Path) -> dict:
    log = capture.with_suffix(".log")
    try:
        lines = log.read_text(errors="replace").splitlines()
    except OSError:
        return {"armed": [], "disarmed": [], "problems": ["no diaggulp log next to the capture"]}
    armed = [ln for ln in lines if re.search(r"\b(armed|enabled|subscribed)\b", ln, re.I)
             and "disarm" not in ln.lower()]
    disarmed = [ln for ln in lines if re.search(r"disarmed|restored", ln, re.I)]
    problems = [ln for ln in lines if re.search(r"error|fail|timed out|not verified|WARN",
                                                ln, re.I)]
    summary = next((ln for ln in reversed(lines) if re.search(r"bytes in .*s \(", ln)), "")
    return {"armed": armed, "disarmed": disarmed, "problems": problems, "summary": summary,
            "all": lines}


#: What diaggulp can turn on, how its log says it did, and how it says it turned it off.
#: QSH metrics (0x9002) has no turn-off in diaggulp yet: it can only show ✗.
PLANES = [
    ("log packets", r"subscribed to|armed .*log mask", r"disarmed log mask"),
    ("debug msgs (F3)", r"enabled all F3|F3 .*runtime levels", r"restored the pre-arm F3"),
    ("QSH trace", r"armed QSH trace", r"QSH-trace disarm|disarmed QSH trace"),
    ("QSH metrics", r"enabled QSH metrics", r"disabled QSH metrics|disarmed QSH metrics"),
    ("events", r"enabled DIAG event reporting|event mask armed", r"disarmed event reporting"),
]


def planes_state(g: dict) -> dict:
    out = {}
    lines = g.get("all") or (g.get("armed", []) + g.get("disarmed", []))
    for name, on_re, off_re in PLANES:
        armed = any(re.search(on_re, ln) for ln in lines)
        off_ln = next((ln for ln in lines if re.search(off_re, ln)), "")
        st = {"armed": armed, "off": bool(off_ln),
              "verified": bool(off_ln) and "VERIFIED" in off_ln and "NOT verified" not in off_ln}
        if armed and not off_ln:
            st["note"] = ("diaggulp has no turn-off for this yet; the modem may "
                          "still be sending it" if name == "QSH metrics" else "no turn-off line")
        elif off_ln and not st["verified"]:
            st["note"] = "turn-off sent, not verifiable on the stream"
        out[name] = st
    return out


def progress(what: str, on_line):
    """An ``on_progress`` for one pass over the capture. It shows how far the
    pass is, in bytes of the file: ``counting frames: 59% (16.8 of 28.1 MB)``."""
    return lambda done, total, line: on_line(
        f"{what}: {100 * done // max(total, 1)}% ({done / 1e6:.1f} of {total / 1e6:.1f} MB)")


def run(capture: Path, on_line=lambda x: None) -> dict:
    capture = Path(capture)
    on_line("counting frames")
    st = capture_stats.scan_file(capture, on_progress=progress("counting frames", on_line))
    on_line("asking diaggrok which log codes and versions it decodes")
    try:
        parsers = coverage.check(capture, on_progress=progress("checking decoders", on_line))
        parser_error = None
        capture.with_suffix(".check.parsers.json").write_text(json.dumps(parsers, indent=1))
    except Exception as exc:              # a decoder bug must not lose the rest of the check
        parsers, parser_error = {}, f"{type(exc).__name__}: {exc}"
    cats = sorted(st.rows("category", window_s=1e9), key=lambda x: -x.bytes)
    logs = sorted(st.rows(capture_stats.LOG, window_s=1e9), key=lambda x: -x.count)
    res = {
        "capture": str(capture), "bytes": capture.stat().st_size,
        "frames": st.total.count, "bad_crc": st.bad_crc, "dropped_bytes": st.dropped_bytes,
        "categories": [{"name": c.name, "count": c.count, "bytes": c.bytes} for c in cats],
        "log_codes": [{"code": f"0x{c.key:04X}", "name": coverage.pair_name(c.key),
                       "count": c.count, "bytes": c.bytes} for c in logs],
        "events": len(st.codes[capture_stats.EVENT]),
        "diaggulp": diaggulp_log(capture),
        "parsers": parsers.get("pairs", []),
        "parser_tool_error": parser_error,
    }
    capture.with_suffix(".check.json").write_text(json.dumps(res, indent=1))
    return res


def version_label(p: dict) -> str:
    """A checked pair's version in hex: ``v0x02``, ``v0x00030000`` where the code
    keeps a u32, ``v0x02?`` when it was assumed, ``v-`` when there is none."""
    return coverage.version_label(int(p["code"], 16), p["version"],
                                  bool(p.get("version_assumed")))


def report_lines(res: dict, NORMAL=0, HEAD=0, OK=0, WARN=0, BAD=0, DIM=0) -> list:
    L = []
    mb = res["bytes"] / 1e6
    L.append((f"{Path(res['capture']).name}", HEAD))
    L.append((f"{mb:.1f} MB · {res['frames']:,} frames · {res['bad_crc']} bad checksum"
              + (f" · {res['dropped_bytes']:,} bytes skipped" if res["dropped_bytes"] else ""),
              OK if not res["bad_crc"] else WARN))
    g = res["diaggulp"]
    if g.get("summary"):
        L.append((g["summary"].replace("diaggulp: ", ""), DIM))
    L.append(("", NORMAL))
    L.append(("Did it work", HEAD))
    have = {c["name"] for c in res["categories"]}
    planes = planes_state(g)
    knows = any(st["armed"] for st in planes.values())   # the log says what was armed
    for want, label, plane in (("LOG", "log packets", "log packets"),
                               ("F3", "debug messages (F3)", "debug msgs (F3)"),
                               ("EVENT", "events", "events"), ("QSH", "QSH trace", "QSH trace")):
        hit = any(want.lower() in n.lower() for n in have)
        if hit:
            L.append((f"  ✓ {label}", OK))
        elif knows and not planes[plane]["armed"]:
            L.append((f"  – {label}: not asked for", DIM))    # the preset left it off
        else:
            L.append((f"  ✗ {label}", WARN))
    left_on = [p for p, st in planes.items() if st["armed"] and not st["off"]]
    unverified = [p for p, st in planes.items() if st["off"] and not st["verified"]]
    if not any(st["armed"] for st in planes.values()):
        L.append(("  ? no arming lines in diaggulp's log", WARN))
    elif left_on:
        L.append((f"  ✗ NOT fully turned off: {', '.join(left_on)} stayed on", BAD))
    elif unverified:
        L.append((f"  ~ turned off; {', '.join(unverified)} not verifiable (nothing was flowing)",
                  WARN))
    else:
        L.append(("  ✓ everything it turned on was turned back off and verified", OK))
    for p, st in planes.items():
        if not st["armed"]:
            continue
        mark = "✓" if st["off"] and st["verified"] else "~" if st["off"] else "✗"
        why = st.get("note", "")
        L.append((f"     {mark} {p:<16} {why}", OK if mark == "✓" else WARN if mark == "~" else BAD))
    problems = g.get("problems", [])
    if not planes["debug msgs (F3)"]["armed"]:   # F3 was never armed: nothing to restore is right
        problems = [ln for ln in problems if "nothing to restore" not in ln]
    for ln in problems[:6]:
        L.append(("  ! " + ln.replace("diaggulp: ", "")[:150], WARN))
    L.append(("", NORMAL))
    L.append(("What flowed", HEAD))
    for c in res["categories"]:
        L.append((f"  {c['name']:<28} {c['count']:>10,} msgs  {c['bytes'] / 1e6:8.2f} MB", NORMAL))
    pairs = res["parsers"]
    L.append(("", NORMAL))
    if res.get("parser_tool_error"):
        L.append(("Parser check failed: " + res["parser_tool_error"].splitlines()[-1], BAD))
    else:
        bad = [p for p in pairs if p["status"] != "parsed"]
        L.append((f"Log codes and versions: {len(pairs)} pair(s), "
                  f"{len(bad)} without a working parser", WARN if bad else HEAD))
        vw = max((len(version_label(p)) for p in pairs), default=0)
        for p in sorted(pairs, key=lambda p: (p["status"] == "parsed", -p["count"])):
            mark = "✓" if p["status"] == "parsed" else "✗"
            L.append((f"  {mark} {p['code']} {version_label(p):<{vw}} {p['count']:>8,}  "
                      f"{(p['name'] or '')[:44]:<44} {p['status'] if p['status'] != 'parsed' else ''}",
                      NORMAL if p["status"] == "parsed" else WARN))
    return L
