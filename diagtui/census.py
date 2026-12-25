"""Record formats the decoder does not know yet, and a counts-only report to share.

After a capture, the capture check (``diagtui.check``) says per (log code,
version) whether diaggrok decodes it. A pair whose parser exists but returns
nothing for that version is a format diaggrok has not seen. The person holding
the modem can help pin it without sharing the capture: ``diaggrok.census``
turns those records into counts only, behind its identity gate. diagtui runs it
with the self-check always on and saves the text, ready to paste, as
``census-<code>-v<version>.txt`` in the session folder.

The report is exactly what ``diagcensus <capture> --code C --version V
--self-check`` prints. There is no second gate here: the identity rules are
census's, so a weaker copy cannot drift from them.

QCSuper and tshark, when installed, make a fuller report. QCSuper reads flat
DLF, not diaggulp's HDLC, so the conversion happens here, in a temporary folder
that is removed afterwards (the converted file and the pcap hold the same cell
identities as the capture).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from diaggrok import census as dc
from diaggrok import registry
from diaggrok.dlf import iter_records, pack_records

#: The capture check's status for a registered parser that decodes none of the
#: sampled records of a version (``diaggrok.coverage.STATUSES``).
NOT_DECODED = "parser does not decode this version"

#: Names people who know modems use, for the codes most likely to show up here.
#: Anything else gets the first clause of its parser's description.
PLAIN_NAMES = {
    0xB0C0: "LTE RRC messages",
    0xB0EC: "LTE NAS messages (EMM, from the network)",
    0xB0ED: "LTE NAS messages (EMM, to the network)",
    0xB0E2: "LTE NAS messages (ESM, from the network)",
    0xB0E3: "LTE NAS messages (ESM, to the network)",
    0xB821: "5G NR RRC messages",
    0xB193: "LTE serving cell measurements",
    0xB192: "LTE neighbour cell measurements",
}

QCSUPER_TIMEOUT_S = 1800


class CensusError(Exception):
    pass


def plain_name(code: int) -> str:
    if code in PLAIN_NAMES:
        return PLAIN_NAMES[code]
    entry = registry.parser_info(code)
    desc = " ".join((getattr(entry, "description", "") or "").split())
    for sep in (" — ", " -- ", " (", "; ", ". ", ": "):
        desc = desc.split(sep)[0]
    desc = desc.strip(" .;:,")
    if desc and not desc.upper().startswith(("LOG_", "0X")) and len(desc) <= 60:
        return desc
    return "Log records"


@dataclass(frozen=True)
class Unknown:
    """One (log code, version) the decoder refused in a capture."""
    code: int
    version: int
    count: int

    @property
    def name(self) -> str:
        return plain_name(self.code)

    @property
    def line(self) -> str:
        return (f"{self.name} (0x{self.code:04X}): {self.count:,} records in a format "
                f"the decoder doesn't know yet (version 0x{self.version:02X})")

    @property
    def report_name(self) -> str:
        return f"census-0x{self.code:04X}-v{self.version:02X}.txt"


def censusable(code: int) -> bool:
    """Can a census report on this code? diaggrok.census groups records by
    byte 0, so only codes whose version is that byte qualify. A code the
    registry marks version-less has no version there."""
    entry = registry.parser_info(code)
    return entry is not None and entry.version_field == "u8" and not entry.version_less


def unknown_versions(check_res: dict | None) -> list[Unknown]:
    """The flagged pairs in a saved capture check (``<capture>.check.json``),
    busiest first. A pair with no version (``null`` in the file) is never one."""
    out = []
    for p in (check_res or {}).get("parsers") or []:
        if p.get("status") != NOT_DECODED or p.get("version_assumed"):
            continue
        v = p.get("version")
        try:
            code = int(p["code"], 16)
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(v, int) and 0 <= v <= 0xFF and censusable(code):
            out.append(Unknown(code, v, int(p.get("count") or 0)))
    return sorted(out, key=lambda u: (-u.count, u.code, u.version))


def oracles() -> dict[str, str | None]:
    """The optional tools on PATH that make a fuller report."""
    return {"qcsuper": shutil.which("qcsuper"), "tshark": shutil.which("tshark")}


def qcsuper_pcap(capture: Path, code: int, work: Path, exe: str = "qcsuper") -> Path:
    """Run QCSuper over the capture's ``code`` records; return its GSMTAP pcap.

    QCSuper's ``--dlf-read`` takes flat DLF, so the records are repacked with
    diaggrok first. Only ``code`` goes in: the census joins on nothing else."""
    flat, pcap = work / "records.dlf", work / "qcsuper.pcap"
    recs = [r for r in iter_records(dc.read_capture_bytes(capture)) if r[0] == code]
    if not recs:
        raise CensusError(f"the capture holds no 0x{code:04X} records")
    flat.write_bytes(pack_records(recs))
    r = subprocess.run([exe, "--dlf-read", str(flat), "--pcap-dump", str(pcap)],
                       capture_output=True, text=True, timeout=QCSUPER_TIMEOUT_S,
                       env={**os.environ, "TZ": "UTC"})
    if r.returncode != 0 or not pcap.is_file():
        last = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["no output"]
        raise CensusError(f"QCSuper failed (exit {r.returncode}): {last[0][:160]}")
    return pcap


def report_text(capture: Path, code: int, version: int, qcsuper: Path | None = None,
                tshark: bool = False) -> tuple[str, int]:
    """The census of one (code, version), as ``diagcensus ... --self-check``
    prints it. Returns the text and how many lines the gate withheld."""
    c = dc.census(capture, code, [version], qcsuper, tshark)
    ids: set[int] = set()
    for vc in c.versions.values():
        ids |= vc.id_values
    lines, withheld = dc.gated(dc.render(c), ids)
    lines.append(f"# identity gate: {withheld} line(s) withheld" if withheld
                 else "# identity gate: clean")
    return "\n".join(lines) + "\n", withheld


@dataclass
class Report:
    unknown: Unknown
    path: Path
    withheld: int
    extras: list[str]          # what the fuller run added ("QCSuper", "tshark")
    skipped: list[str]         # what it tried and could not use, in words


def make_reports(capture: Path, unknowns: list[Unknown], folder: Path, fuller: bool = False,
                 on_line=lambda x: None) -> list[Report]:
    """Write one report per flagged pair into ``folder``. ``fuller`` adds the
    QCSuper join and the tshark pass for whichever of the two is installed."""
    tools = oracles() if fuller else {"qcsuper": None, "tshark": None}
    out = []
    for i, u in enumerate(unknowns, 1):
        extras, skipped = [], []
        nth = f"report {i} of {len(unknowns)}: " if len(unknowns) > 1 else ""
        with tempfile.TemporaryDirectory(prefix="diagtui-census-") as tmp:
            pcap = None
            if tools["qcsuper"]:
                on_line(f"{nth}QCSuper is reading the {u.name}")
                try:
                    pcap = qcsuper_pcap(capture, u.code, Path(tmp), tools["qcsuper"])
                    extras.append("QCSuper")
                except (CensusError, OSError, subprocess.TimeoutExpired) as exc:
                    skipped.append(f"QCSuper: {exc}")
            if tools["tshark"]:
                extras.append("tshark")
            on_line(f"{nth}counting {u.name}, version 0x{u.version:02X}")
            text, withheld = report_text(capture, u.code, u.version, pcap,
                                         bool(tools["tshark"]))
        path = folder / u.report_name
        tmp_path = path.with_suffix(".txt.tmp")
        tmp_path.write_text(text)
        tmp_path.replace(path)
        out.append(Report(u, path, withheld, extras, skipped))
    return out


def share_lines(path: Path, capture_name: str = "") -> list[str]:
    """What to do with a saved report, then the report itself."""
    try:
        text = path.read_text()
    except OSError as exc:
        return [f"Could not read {path}: {exc}"]
    body = text.splitlines()
    withheld = next((ln for ln in reversed(body) if ln.startswith("# identity gate:")), "")
    cap = capture_name or "the capture"
    out = ["Paste the whole text of this file where you were asked for it:",
           f"  {path}",
           "It holds counts only: no cell identities and no message contents.",
           f"Do not share {cap}, or any other file in this folder:",
           "  they hold your cell's identity (cell IDs, channel numbers, network codes)."]
    if withheld and "clean" not in withheld:
        out += ["Some lines were held back because a count matched one of your cell's",
                "  identity values. That is the report being careful: paste it as it is."]
    return out + ["", "─" * 30 + " the report " + "─" * 30, *body]


def saved_reports(folder: Path) -> list[Path]:
    return sorted(folder.glob("census-0x*-v*.txt"))


def wrap(lines: list, width: int, indent: str = "    ") -> list:
    """Long lines continue on the next line, indented; never cut off."""
    out = []
    width = max(20, width)
    for ln in lines:
        text, sty = ln if isinstance(ln, tuple) else (ln, None)
        while len(text) > width:
            cut = text.rfind(" ", len(indent) + 1, width)
            cut = cut if cut > width // 2 else width
            out.append((text[:cut], sty) if sty is not None else text[:cut])
            text = indent + text[cut:].lstrip()
        out.append((text, sty) if sty is not None else text)
    return out
