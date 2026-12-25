"""Log code AND version, in hex, on the live table and on the capture check.

The live table on the Logging page had one row per log code and no version. The
capture check printed the version in decimal, so a u32 version read ``v196608``.
Both now show ``0xB0C0 v0x02``: one row per (code, version), named by the same
function, and a pair with no parser is said so while logging, not only after Stop.

Every frame is built here from the documented LOG header. No byte comes from a
capture.
"""
from __future__ import annotations

import contextlib
import json
import os
import struct
from types import SimpleNamespace

import pytest

from diaggrok import capture_stats as ds
from diaggrok import coverage, registry
from diagmunge import ports
from diagtui import census, check, logging_ as lg, store, ui

RRC = 0xB0C0            # its version is byte 0
U32 = 0xB8B5            # its version is a u32
NOPARSER = 0xFE03       # a range no parser uses
AT3 = 0xFE21            # a toy parser is put here, with its version in byte 3
ANYV = 0xFE23           # and one here, for every version, with its version in byte 0
ONLY1 = 0xFE22          # and one here, for version 1 alone
NOVER = 0xFE24          # and one here, on a code the registry says has no version
V3 = struct.pack("<I", 0x00030000)


def _log(code: int, body: bytes) -> bytes:
    n = 12 + len(body)
    return ds.encode_frame(struct.pack("<BBHHHQ", 0x10, 0, n, n, code, 1) + body)


def _capture(tmp_path, *frames: bytes):
    cap = tmp_path / "diag-x-signalling.hdlc"
    cap.write_bytes(b"".join(frames))
    return cap


def _live(cap, md=None) -> list:
    md = md or SimpleNamespace(tails={})
    return ui.live_breakdown(md, SimpleNamespace(key="k"), cap, True, "signalling")


def _top(rows: list) -> list:
    """The rows of the per-pair table (after its header, before the totals line)."""
    i = next(i for i, r in enumerate(rows) if r.label.startswith("Top log codes"))
    return [r for r in rows[i + 1:] if r.label[2:4] == "0x"]


def _mixed(tmp_path):
    return _capture(tmp_path,
                    _log(RRC, b"\x02" + b"\x00" * 19) * 5, _log(RRC, b"\x0d" + b"\x00" * 19) * 3,
                    _log(U32, V3 + b"\x00" * 16) * 2, _log(NOPARSER, b"\x07" + b"\x00" * 19))


# ── the label ────────────────────────────────────────────────────────────────

def test_a_version_is_hex_at_the_width_its_code_keeps_it():
    assert registry.parser_info(RRC).version_field == "u8"
    assert registry.parser_info(U32).version_field == "u32le"
    assert coverage.version_label(RRC, 2) == "v0x02"
    assert coverage.version_label(RRC, 13) == "v0x0D"
    assert coverage.version_label(U32, 0x00030000) == "v0x00030000"
    assert coverage.version_label(NOPARSER, 7, assumed=True) == "v0x07?"
    assert coverage.version_label(RRC, None) == "v-"


@contextlib.contextmanager
def _toy(code: int, description: str, func=None, **how):
    """A toy parser on ``code``, removed afterwards: the test then does not depend
    on which parsers are installed, or on how they are registered. It decodes
    every record unless ``func`` is given."""
    assert not registry.entries_for(code)
    registry.register(code, name=f"Toy{code:04X}", description=description, version=1,
                      author="test", source_type="re", source_detail="test fixture",
                      replace=True, **how)(func or (lambda log_time, data: {"n": len(data)}))
    try:
        yield code
    finally:
        registry._registry.pop(code, None)
        registry._overrides.pop(code, None)


@pytest.fixture
def byte3():
    """A toy parser whose version is byte 3."""
    with _toy(AT3, "Toy byte-3 report — test", version_field="u8@3") as code:
        yield code


@pytest.fixture
def anyv():
    """A toy parser that takes every version of its code, the version in byte 0."""
    with _toy(ANYV, "Toy counter report — test") as code:
        yield code


@pytest.fixture
def only_v1():
    """A toy code with a parser for version 1 alone. What the reader says then
    depends on the record: every other first byte is a guess."""
    with _toy(ONLY1, "Toy v1 report — test", log_version=1) as code:
        yield code


def test_a_version_byte_that_is_not_byte_0_reads_the_same(byte3, tmp_path):
    read = coverage.version_reader()
    version, assumed = read(byte3, b"\xEE" * 3 + b"\x0a" + b"\x00" * 4)
    assert (version, assumed) == (0x0A, False)
    assert coverage.version_label(byte3, version, assumed) == "v0x0A"
    # and on both screens: byte 0 (0xEE) is not what they show
    cap = _capture(tmp_path, _log(byte3, b"\xEE" * 3 + b"\x0a" + b"\x00" * 16) * 3)
    assert [r.label[:2 + ui.NAME_W] for r in _top(_live(cap))] == [
        "  0xFE21 v0x0A Toy byte-3 repo"]
    assert _pair_lines(check.run(cap)) == [
        "  ✓ 0xFE21 v0x0A        3  " + f"{'Toy byte-3 report':<44} "]


# ── the capture check ────────────────────────────────────────────────────────

def _pair(code, version, count, name, status="parsed", **more):
    return {"code": f"0x{code:04X}", "version": version, "count": count, "name": name,
            "status": status, **more}


def _res(pairs: list) -> dict:
    return {"capture": "diag-x.hdlc", "bytes": 1000, "frames": 10, "bad_crc": 0,
            "dropped_bytes": 0, "categories": [{"name": "LOG", "count": 10, "bytes": 1000}],
            "diaggulp": {"armed": [], "disarmed": [], "problems": []},
            "parsers": pairs, "parser_tool_error": None}


def _pair_lines(res: dict) -> list[str]:
    return [t for t, _ in check.report_lines(res) if t.startswith(("  ✓ 0x", "  ✗ 0x"))]


def test_capture_check_shows_hex_versions():
    lines = _pair_lines(_res([
        _pair(RRC, 2, 1204, "LTE_RRC_OTA_MSG", version_assumed=False),
        _pair(RRC, 13, 300, "LTE_RRC_OTA_MSG", version_assumed=False),
        _pair(NOPARSER, 7, 5, "TOY", "no parser", version_assumed=True)]))
    assert lines == [
        "  ✗ 0xFE03 v0x07?        5  " + f"{'TOY':<44} no parser",
        "  ✓ 0xB0C0 v0x02     1,204  " + f"{'LTE_RRC_OTA_MSG':<44} ",
        "  ✓ 0xB0C0 v0x0D       300  " + f"{'LTE_RRC_OTA_MSG':<44} "]


def test_capture_check_keeps_its_columns_with_a_u32_version():
    lines = _pair_lines(_res([
        _pair(RRC, 2, 1204, "LTE_RRC_OTA_MSG"),            # a check saved without the flag
        _pair(U32, 0x00030000, 88, "NR5G_ML1_MEAS_B8B5", version_assumed=False),
        _pair(NOPARSER, 7, 5, "TOY", "no parser", version_assumed=True),
        _pair(0xFE04, None, 2, "NONE", "no parser", version_assumed=True)]))
    text = "\n".join(lines)
    assert "0xB8B5 v0x00030000 " in text and "v196608" not in text
    assert "0xB0C0 v0x02 " in text and "0xFE03 v0x07? " in text and "0xFE04 v- " in text
    # the count and the name start in the same column on every row
    assert len({ln.index(n) for ln, n in zip(sorted(lines), ("LTE_RRC", "NR5G", "TOY", "NONE"))
                }) == 1
    assert {ln[11:24].rstrip() for ln in lines} == {"v0x02", "v0x00030000", "v0x07?", "v-"}


def test_a_real_check_of_a_capture_reads_in_hex(tmp_path):
    res = check.run(_mixed(tmp_path))
    text = "\n".join(_pair_lines(res))
    assert "0xB0C0 v0x02 " in text and "0xB0C0 v0x0D " in text
    assert "0xB8B5 v0x00030000 " in text
    assert any("0xFE03 v0x07? " in ln and ln.endswith("no parser") for ln in text.splitlines())


# ── the live table ───────────────────────────────────────────────────────────

def test_live_table_has_one_row_per_code_and_version(tmp_path):
    top = _top(_live(_mixed(tmp_path)))
    labels = [r.label for r in top]
    assert [x.split()[:2] for x in labels if "0xB0C0" in x] == [
        ["0xB0C0", "v0x02"], ["0xB0C0", "v0x0D"]]            # two rows for one code
    assert any(x.startswith("  0xB8B5 v0x00030000 ") for x in labels)
    assert len(top) == 4
    count = {tuple(x.split()[:2]): x for x in labels}
    assert f"{5:>12,}" in count["0xB0C0", "v0x02"]
    assert f"{3:>12,}" in count["0xB0C0", "v0x0D"]


def test_a_pair_with_no_parser_is_said_so_while_logging(tmp_path):
    top = _top(_live(_mixed(tmp_path)))
    row = next(r for r in top if "0xFE03" in r.label)
    assert "no parser" in coverage.STATUSES                  # the capture check's wording
    assert row.label.startswith("✗ 0xFE03 v0x07? ") and row.label.endswith("  no parser")
    assert row.style == ui.WARN
    decoded = [r for r in top if "0xFE03" not in r.label]
    assert decoded and all(r.label.startswith("  0x") and "no parser" not in r.label
                           for r in decoded)


def test_live_table_and_capture_check_name_a_pair_the_same(tmp_path):
    # A code with no LOG_ constant: its name is the first clause of its parser's description.
    code = next(c for c in registry.registered_codes()
                if not coverage.log_name(c) and coverage.pair_name(c)
                and registry.parser_info(c).version_field == "u8")
    cap = _capture(tmp_path, _log(code, b"\x02" + b"\x00" * 19) * 4,
                   _log(RRC, b"\x02" + b"\x00" * 19) * 2)
    labels = [r.label for r in _top(_live(cap))]
    res = check.run(cap)
    assert {p["code"] for p in res["parsers"]} == {f"0x{code:04X}", "0xB0C0"}
    for p in res["parsers"]:
        assert p["name"] == coverage.pair_name(int(p["code"], 16)) != ""
        want = f"  {p['code']} v0x02 {p['name']}"[:2 + ui.NAME_W]
        assert any(x.startswith(want) for x in labels), (want, labels)
    assert coverage.pair_name(RRC) == "LTE_RRC_OTA_MSG"
    # the per-code list saved in check.json is named the same way
    assert {c["code"]: c["name"] for c in res["log_codes"]} == \
        {p["code"]: p["name"] for p in res["parsers"]}


def test_live_tables_share_their_number_columns(tmp_path):
    rows = _live(_mixed(tmp_path))
    heads = [r.label for r in rows if "msgs/s" in r.label]
    assert len(heads) == 2 and len({h.index("msgs/s") for h in heads}) == 1
    assert heads[1].startswith("Top log codes and versions ")
    cat = next(r.label for r in rows if r.label.startswith("  LOG"))
    top = _top(rows)[0].label
    assert len(cat) == 2 + ui.NAME_W + 9 + 9 + 12            # name, msgs/s, kB/s, total
    assert cat[-1].isdigit() and top[len(cat) - 1].isdigit()     # totals end in one column
    assert top.index("%") == len(cat) + 5                    # then the share


def test_the_headline_code_keeps_its_whole_name(tmp_path):
    # "0xB0C0 v0x02 " leaves the name 15 characters: LTE_RRC_OTA_MSG, uncut.
    assert ui.NAME_W == 28
    top = _top(_live(_mixed(tmp_path)))
    assert top[0].label[:2 + ui.NAME_W + 9] == "  0xB0C0 v0x02 LTE_RRC_OTA_MSG" + f"{5.0:>9.1f}"


def test_a_wide_window_gives_the_name_more_room(tmp_path):
    cap = _mixed(tmp_path)
    assert ui.name_width(SimpleNamespace()) == ui.NAME_W
    assert ui.name_width(SimpleNamespace(view=(22, 27, 10))) == ui.NAME_W
    assert ui.name_width(SimpleNamespace(view=(22, 67, 10))) == ui.NAME_W      # 120 columns
    assert ui.name_width(SimpleNamespace(view=(22, 78, 10))) == ui.NAME_W
    assert ui.name_width(SimpleNamespace(view=(22, 79, 10))) == ui.NAME_W + 1  # 132 columns
    wide = ui.name_width(SimpleNamespace(view=(22, 200, 10)))
    assert wide == 44                                    # the capture check's name column
    rows = _live(cap, SimpleNamespace(tails={}, view=(22, 200, 10)))
    head = next(r.label for r in rows if r.label.startswith("Top log codes"))
    row = next(r for r in _top(rows) if "0xFE03" in r.label)
    assert len(row.label) == 2 + wide + 9 + 9 + 12 + 6 + len("  no parser")
    assert row.label.endswith("  no parser")
    # the row uses the wider column: its first number ends under "msgs/s"
    end = head.index("msgs/s") + len("msgs/s")
    assert end == 2 + wide + 9
    assert row.label[end - 1].isdigit() and row.label[end] == " "
    assert row.label[2 + wide - 1] == " " and row.label[2 + wide:end].strip()[0].isdigit()


@pytest.mark.parametrize("columns,start,one_line", [
    (132, "✗ 0xFE03", True),          # the no-parser row, its two words included
    (120, "  0xB8B5", True),          # a row with a parser
    (120, "✗ 0xFE03", False),         # there "no parser" goes to the next line
])
def test_a_row_is_one_line_where_the_window_has_room(tmp_path, monkeypatch, columns, start,
                                                     one_line):
    md = _logging_page(tmp_path, monkeypatch,
                       _log(U32, V3 + b"\x00" * 16) * 1234 + _log(NOPARSER, b"\x07") * 77)
    ui.draw(md, ui.TextCanvas(columns, 60))
    assert md.view[1] == columns - 53
    lines = md.lines()
    row = next(ln.row for ln in lines if ln.left.startswith(start))
    mine = [ln.left for ln in lines if ln.row is row]
    assert (len(mine) == 1) is one_line, mine
    assert all(len(x) <= md.view[1] for x in mine)
    if not one_line:
        assert mine[0].rstrip().endswith("%") and mine[1].strip() == "no parser"


def test_a_silent_pair_is_marked_quiet(tmp_path, monkeypatch):
    cap = _mixed(tmp_path)
    md = SimpleNamespace(tails={})
    assert not any("quiet" in r.label for r in _top(_live(cap, md)))
    later = ui.time.monotonic() + 11
    monkeypatch.setattr(ui.time, "monotonic", lambda: later)
    top = _top(_live(cap, md))
    assert len(top) == 4
    for r in top:
        if "0xFE03" in r.label:      # "no parser" first, so the two words wrap between them
            assert r.label.endswith("%  no parser  quiet") and r.style == ui.WARN
        else:
            assert r.label.endswith("%  quiet") and r.style == ui.DIM


# ── a code whose first byte is not a version ─────────────────────────────────
#
# Some codes start with a counter or a type number where others keep a version,
# and a parser for the code does not change that. Seen on real modems: a version
# byte takes one or two values in a capture, such a byte six or more. So a code
# with more than ui.VERSIONS_MAX values there gets one row, with or without a parser.

def _counting(n_values: int, frames: int = 600, code: int = NOPARSER) -> bytes:
    """``frames`` records of ``code``, their first byte going round ``n_values``
    values, as a counter there would."""
    return b"".join(_log(code, bytes([i % n_values]) + b"\x00" * 59) for i in range(frames))


def _share(row) -> int:
    return int(row.label.split("%")[0].split()[-1])


def _count(row) -> int:
    """A row's total, from its own column: msgs/s can hold the same digits."""
    return int(row.label.split("%")[0].split()[-2].replace(",", ""))


def _cv(row) -> list[str]:
    """A row's code and version, as shown."""
    return row.label[2:].split()[:2]


def test_a_first_byte_that_is_no_version_gives_the_code_one_row(tmp_path):
    cap = _capture(tmp_path, _counting(256), _log(RRC, b"\x02" + b"\x00" * 19) * 80,
                   _log(U32, V3 + b"\x00" * 16) * 80)
    top = _top(_live(cap))
    mine = [r for r in top if "0xFE03" in r.label]
    assert len(mine) == 1 and len(top) == 3
    row = mine[0]
    assert row is top[0]                                 # the busiest, so listed first
    assert row.label.startswith("✗ 0xFE03 v? ") and row.label.endswith("  no parser")
    assert _count(row) == 600                            # every record of the code
    assert _share(row) > 50 and row.style == ui.WARN     # its true share, not 256 slivers
    assert sum(_share(r) for r in top) in (99, 100, 101)


def test_a_code_with_a_parser_folds_the_same_way_without_the_cross(anyv, tmp_path):
    # The code has a parser, and here its first byte takes six values: one plain row.
    assert registry.parser_info(anyv) is not None
    cap = _capture(tmp_path, _counting(6, 60, anyv), _log(U32, V3 + b"\x00" * 60) * 80)
    top = _top(_live(cap))
    mine = [r for r in top if "0xFE23" in r.label]
    assert len(mine) == 1 and len(top) == 2
    row = mine[0]
    assert row.label.startswith("  0xFE23 v? Toy counter report ")   # no cross, no guess mark
    assert "no parser" not in row.label and row.label.rstrip().endswith("%")
    assert _count(row) == 60                             # all six values in one count
    assert _share(row) < 50 and row.style == ui.NORMAL   # under half: not amber either
    assert sum(_share(r) for r in top) in (99, 100, 101)


def test_a_folded_code_with_a_parser_over_half_the_data_is_amber(anyv, tmp_path):
    cap = _capture(tmp_path, _counting(6, 600, anyv), _log(U32, V3 + b"\x00" * 16) * 80)
    row = _top(_live(cap))[0]
    assert row.label.startswith("  0xFE23 v? ") and "no parser" not in row.label
    assert _share(row) > 50 and row.style == ui.WARN     # amber for its share alone


@pytest.mark.parametrize("code,mark", [(NOPARSER, "?"), (ANYV, "")])
def test_four_values_keep_a_row_each_and_five_fold(anyv, tmp_path, code, mark):
    assert ui.VERSIONS_MAX == 4
    other = _log(U32, V3 + b"\x00" * 16)
    top = _top(_live(_capture(tmp_path, _counting(4, 40, code), other)))
    assert sorted(_cv(r) for r in top if f"0x{code:04X}" in r.label) == [
        [f"0x{code:04X}", f"v0x0{v}{mark}"] for v in range(4)]
    # one more value and the byte is taken for what it is
    top = _top(_live(_capture(tmp_path, _counting(5, 40, code), other)))
    mine = [r for r in top if f"0x{code:04X}" in r.label]
    assert [_cv(r) for r in mine] == [[f"0x{code:04X}", "v?"]]
    assert _count(mine[0]) == 40
    assert mine[0].label.startswith("✗" if mark else " ")


@pytest.mark.parametrize("code,mark", [(NOPARSER, "?"), (ANYV, "")])
def test_a_record_with_no_version_is_not_one_more_value(anyv, tmp_path, code, mark):
    # Four values, and two records too short to hold a version: five rows, the
    # short records in their own ("v-"). They are not a fifth value.
    short = _log(code, b"") * 2
    top = _top(_live(_capture(tmp_path, _counting(4, 20, code), short)))
    assert sorted(_cv(r) for r in top) == [[f"0x{code:04X}", "v-"]] + [
        [f"0x{code:04X}", f"v0x0{v}{mark}"] for v in range(4)]
    assert {r.label[2:].split()[1]: _count(r) for r in top}["v-"] == 2
    # with a fifth value the code is one row, and the short records are in it
    top = _top(_live(_capture(tmp_path, _counting(5, 20, code), short)))
    assert [_cv(r) for r in top] == [[f"0x{code:04X}", "v?"]] and _count(top[0]) == 22


def test_a_version_byte_that_is_not_byte_0_folds_on_its_own_values(byte3, tmp_path):
    # The toy code keeps its version in byte 3: nine values there fold it, and
    # nine values of byte 0 with one version do not.
    cap = _capture(tmp_path, *[_log(byte3, b"\x00" * 3 + bytes([v]) + b"\x00" * 8)
                               for v in range(9)])
    top = _top(_live(cap))
    assert [r.label[:2 + ui.NAME_W] for r in top] == ["  0xFE21 v? Toy byte-3 report "]
    assert _count(top[0]) == 9 and "no parser" not in top[0].label
    cap = _capture(tmp_path, *[_log(byte3, bytes([v]) * 3 + b"\x01" + b"\x00" * 8)
                               for v in range(9)])
    assert [r.label[:15] for r in _top(_live(cap))] == ["  0xFE21 v0x01 "]


def test_a_folded_code_says_no_parser_only_when_no_record_has_one(only_v1, tmp_path):
    # Seven first bytes: a parser takes one of them and six are guesses. The code
    # is one row, and it is not "no parser": nine of its records have one.
    cap = _capture(tmp_path, _log(only_v1, b"\x01" + b"\x00" * 19) * 9,
                   *[_log(only_v1, bytes([v]) + b"\x00" * 19) for v in range(2, 8)],
                   _log(U32, V3 + b"\x00" * 16) * 40)
    top = _top(_live(cap))
    mine = [r for r in top if "0xFE22" in r.label]
    assert len(mine) == 1 and len(top) == 2
    assert mine[0].label.startswith("  0xFE22 v? Toy v1 report ")
    assert _count(mine[0]) == 15 and "no parser" not in mine[0].label
    assert _share(mine[0]) < 50 and mine[0].style == ui.NORMAL


def test_a_folded_code_whose_parser_took_no_record_says_no_parser(only_v1, tmp_path):
    # The code has a parser, for version 1, and no record here is version 1: six
    # guesses and nothing else. That is "no parser", although one is installed.
    assert registry.entries_for(only_v1)
    cap = _capture(tmp_path, *[_log(only_v1, bytes([v]) + b"\x00" * 19) * 2 for v in range(2, 8)],
                   _log(U32, V3 + b"\x00" * 16) * 40)
    top = _top(_live(cap))
    mine = [r for r in top if "0xFE22" in r.label]
    assert len(mine) == 1 and len(top) == 2 and _count(mine[0]) == 12
    assert mine[0].label.startswith("✗ 0xFE22 v? Toy v1 report ")
    assert mine[0].label.endswith("  no parser")
    assert _share(mine[0]) < 50 and mine[0].style == ui.WARN     # amber for that alone


def test_a_version_with_a_parser_is_one_of_the_four(only_v1, tmp_path):
    # Version 1 and three guesses are four values: four rows, three of them marked.
    def top(guessed) -> list:
        return _top(_live(_capture(
            tmp_path, _log(only_v1, b"\x01" + b"\x00" * 19) * 9,
            *[_log(only_v1, bytes([v]) + b"\x00" * 19) for v in guessed])))

    rows = top((2, 3, 4))
    assert rows[0].label.startswith("  0xFE22 v0x01 ") and _count(rows[0]) == 9
    assert sorted(r.label.split()[:3] for r in rows[1:]) == [
        ["✗", "0xFE22", f"v0x0{v}?"] for v in (2, 3, 4)]
    # a fourth guess is a fifth value: one row, plain, since version 1 has a parser
    rows = top((2, 3, 4, 5))
    assert [_cv(r) for r in rows] == [["0xFE22", "v?"]] and _count(rows[0]) == 13
    assert rows[0].label.startswith("  0xFE22 v? ") and "no parser" not in rows[0].label


def test_a_few_versions_keep_their_rows_and_only_the_guessed_are_marked(only_v1, tmp_path):
    # One version a parser takes and two it does not: three rows, two of them marked.
    cap = _capture(tmp_path, _log(only_v1, b"\x01" + b"\x00" * 19) * 9,
                   *[_log(only_v1, bytes([v]) + b"\x00" * 19) for v in (2, 3)])
    top = _top(_live(cap))
    assert len(top) == 3 and not any(" v? " in r.label for r in top)
    assert top[0].label.startswith("  0xFE22 v0x01 Toy v1 report ")
    assert _count(top[0]) == 9 and "no parser" not in top[0].label
    assert sorted(r.label.split()[:3] for r in top[1:]) == [
        ["✗", "0xFE22", "v0x02?"], ["✗", "0xFE22", "v0x03?"]]
    assert all(r.label.endswith("  no parser") and r.style == ui.WARN for r in top[1:])


def test_the_folded_row_holds_the_numbers_of_the_whole_code(anyv, tmp_path, monkeypatch):
    # Six values, each with its own record size and count, so no one (code, version)
    # counter has the code's numbers.
    frames = [_log(anyv, bytes([v]) + b"\x00" * (20 + 30 * v)) * (v + 2) for v in range(6)]
    cap = _capture(tmp_path, *frames, _log(U32, V3 + b"\x00" * 16) * 7)
    now = ui.time.monotonic()
    monkeypatch.setattr(ui.time, "monotonic", lambda: now)
    md = SimpleNamespace(tails={})
    row = next(r for r in _top(_live(cap, md)) if "0xFE23" in r.label)
    st = md.tails["k"][1].stats
    code = next(r for r in st.rows(ds.LOG, 10, now) if r.key == anyv)
    assert code.count == 2 + 3 + 4 + 5 + 6 + 7 == sum(
        c.count for k, c in st.log_versions.items() if k[0] == anyv)
    assert code.bytes == sum(c.bytes for k, c in st.log_versions.items() if k[0] == anyv)
    assert row.label[2 + ui.NAME_W:].startswith(
        f"{code.rate:>9.1f}{code.byte_rate / 1e3:>9.1f}{code.count:>12,}")
    # and the table hands that row over as it is, keyed by the code alone
    assert ui.pair_rows(st, now) == [code] + [
        r for r in st.rows(ds.LOG_VERSION, 10, now) if r.key[0] == U32]
    assert len({(c.count, c.bytes) for k, c in st.log_versions.items() if k[0] == anyv}) == 6


def test_a_code_that_folds_while_you_watch_is_counted_once_and_stays_folded(anyv, tmp_path,
                                                                            monkeypatch):
    clock = [ui.time.monotonic()]
    monkeypatch.setattr(ui.time, "monotonic", lambda: clock[0])
    cap = _capture(tmp_path, _counting(4, 40, anyv), _log(U32, V3 + b"\x00" * 16) * 3)
    md = SimpleNamespace(tails={})

    def counts() -> dict:
        return {" ".join(_cv(r)): _count(r) for r in _top(_live(cap, md))}

    assert counts() == {"0xFE23 v0x00": 10, "0xFE23 v0x01": 10, "0xFE23 v0x02": 10,
                        "0xFE23 v0x03": 10, "0xB8B5 v0x00030000": 3}
    with open(cap, "ab") as fh:                          # a fifth value arrives
        fh.write(_log(anyv, b"\x04" + b"\x00" * 59) * 2)
    clock[0] += 1
    # one row for the code now, and its 42 records are in no other row
    assert counts() == {"0xFE23 v?": 42, "0xB8B5 v0x00030000": 3}
    assert md.tails["k"][1].stats.log_codes[anyv].count == 42
    with open(cap, "ab") as fh:                          # then one value only, for a while
        fh.write(_log(anyv, b"\x00" + b"\x00" * 59) * 5)
    clock[0] += 30
    assert counts() == {"0xFE23 v?": 47, "0xB8B5 v0x00030000": 3}
    clock[0] += 30                                       # and silence
    top = _top(_live(cap, md))
    assert [_cv(r) for r in top] == [["0xFE23", "v?"], ["0xB8B5", "v0x00030000"]]
    assert all(r.label.endswith("  quiet") for r in top)


@pytest.mark.parametrize("folded", [False, True])
def test_the_table_is_the_twelve_busiest_rows(anyv, tmp_path, folded):
    # Fourteen codes no parser uses, code i seen i + 1 times; with ``folded``, a
    # code folded to one row as well. Each of its fourteen values is busier than
    # any other row, so a cut made before the fold would leave that row alone in
    # the table. It is one of the twelve: the cut comes after the fold.
    codes = [0xFE40 + i for i in range(14)]
    assert not any(registry.entries_for(c) for c in codes)
    frames = [_log(c, b"\x02" + b"\x00" * 19) * (i + 1) for i, c in enumerate(codes)]
    top = _top(_live(_capture(tmp_path, *frames, _counting(14, 280, anyv) if folded else b"")))
    assert len(top) == 12
    want = [f"0x{c:04X}" for c in codes[:1:-1]]              # the two quietest are left out
    if folded:
        assert top[0].label.startswith("  0xFE23 v? ") and _count(top[0]) == 280
        top, want = top[1:], want[:-1]
    assert [r.label.split()[:3] for r in top] == [["✗", c, "v0x02?"] for c in want]


def test_rows_for_a_code_and_for_a_pair_sort_together(anyv, tmp_path):
    # Equal rate and count: the order is then by code, whatever the row is keyed by.
    cap = _capture(tmp_path, _counting(5, 10, NOPARSER), _counting(5, 10, anyv),
                   _log(0xFE04, b"\x02" + b"\x00" * 59) * 10, _log(U32, V3 + b"\x00" * 56) * 10)
    assert not registry.entries_for(0xFE04)
    assert [_cv(r) for r in _top(_live(cap))] == [
        ["0xB8B5", "v0x00030000"], ["0xFE03", "v?"], ["0xFE04", "v0x02?"], ["0xFE23", "v?"]]


def test_a_reader_that_fails_leaves_the_live_view_up(tmp_path, monkeypatch):
    def broken():
        def read(code, data):
            raise RuntimeError("registry trouble")
        return read
    monkeypatch.setattr(coverage, "version_reader", broken)
    rows = _live(_mixed(tmp_path))
    labels = [r.label for r in rows]
    assert any(x.startswith("  LOG") and x.split()[-1] == "11" for x in labels)   # still counted
    assert not any(x.startswith("Top log codes") for x in labels)
    assert any("11 log record(s)" in x and "version could not be read" in x for x in labels)


def test_the_line_about_unread_versions_is_true_of_a_folded_code(anyv, tmp_path, monkeypatch):
    # A reader that fails on some records of a code with one row. That row is the
    # code's own count, so it holds them: the line must not say they are in no row.
    make = coverage.version_reader

    def flaky():
        read = make()

        def some(code, data):
            if data[:1] == b"\xff":
                raise RuntimeError("registry trouble")
            return read(code, data)
        return some
    monkeypatch.setattr(coverage, "version_reader", flaky)
    rows = _live(_capture(tmp_path, _counting(6, 30, anyv),
                          _log(anyv, b"\xff" + b"\x00" * 59) * 7))
    top = _top(rows)
    assert [_cv(r) for r in top] == [["0xFE23", "v?"]] and _count(top[0]) == 30 + 7
    line = next(r for r in rows if "log record(s)" in r.label)
    assert line.label == ("7 log record(s) are in no row above, or only in a v? row: "
                          "their version could not be read.")
    assert line.style == ui.WARN


# ── a code that has no version ───────────────────────────────────────────────
#
# The registry marks some codes as having no version at all (``version_less``,
# or the version field "none"): what their first byte holds is something else.
# Such a code is one pair, shown "v-", however many values that byte takes. It is
# not "v?", which is for a code that is read as having a version.

#: The two ways the registry says it.
NO_VERSION = [dict(version_less=True), dict(version_field="none")]


@pytest.fixture(params=NO_VERSION, ids=["flag", "field"])
def nover(request):
    """A toy parser on a code with no version, said either way."""
    with _toy(NOVER, "Toy type report — test", **request.param) as code:
        yield code


def test_a_code_with_no_version_is_one_plain_row_on_the_live_table(nover, tmp_path, monkeypatch):
    now = ui.time.monotonic()
    monkeypatch.setattr(ui.time, "monotonic", lambda: now)
    cap = _capture(tmp_path, _counting(10, 60, nover), _log(U32, V3 + b"\x00" * 60) * 80)
    md = SimpleNamespace(tails={})
    top = _top(_live(cap, md))
    mine = [r for r in top if "0xFE24" in r.label]
    assert len(mine) == 1 and len(top) == 2              # ten first bytes, one row
    row = mine[0]
    assert row.label.startswith("  0xFE24 v- Toy type report ")      # no cross, not "v?"
    assert "?" not in row.label and "no parser" not in row.label
    assert row.label.rstrip().endswith("%")
    assert _count(row) == 60 and _share(row) < 50 and row.style == ui.NORMAL
    # the row is the pair's own, not the code folded: there was nothing to fold
    st = md.tails["k"][1].stats
    assert [k for k in st.log_versions if k[0] == nover] == [(nover, None)]
    assert not st.version_assumed and st.version_errors == 0
    assert {r.key for r in ui.pair_rows(st, now)} == {(nover, None), (U32, 0x00030000)}


def test_a_code_with_no_version_over_half_the_data_is_amber_for_that_alone(nover, tmp_path):
    cap = _capture(tmp_path, _counting(10, 600, nover), _log(U32, V3 + b"\x00" * 16) * 80)
    row = _top(_live(cap))[0]
    assert row.label.startswith("  0xFE24 v- ") and "no parser" not in row.label
    assert _count(row) == 600 and _share(row) > 50 and row.style == ui.WARN


def test_a_code_with_no_version_keeps_its_row_beside_a_folded_code(nover, anyv, tmp_path):
    # The usual live view: a code the registry marks is "v-", and a code nobody
    # has marked, whose first byte counts, is still folded to "v?".
    cap = _capture(tmp_path, _counting(10, 60, nover), _counting(10, 60, NOPARSER),
                   _log(U32, V3 + b"\x00" * 60) * 60)
    top = _top(_live(cap))
    assert sorted(_cv(r) for r in top) == [
        ["0xB8B5", "v0x00030000"], ["0xFE03", "v?"], ["0xFE24", "v-"]]
    row = next(r for r in top if "0xFE24" in r.label)
    assert row.label.startswith("  0xFE24 v- Toy type report ") and _count(row) == 60
    assert "?" not in row.label and "no parser" not in row.label
    # at the same rate and count the two kinds of row sort by code
    tie = _capture(tmp_path, _counting(10, 10, nover), _counting(5, 10, anyv))
    assert [_cv(r) for r in _top(_live(tie))] == [["0xFE23", "v?"], ["0xFE24", "v-"]]


@pytest.mark.parametrize("how", NO_VERSION, ids=["flag", "field"])
@pytest.mark.parametrize("first", [1, 2], ids=["decoded first", "refused first"])
def test_a_type_the_parser_refuses_shows_on_the_one_line(first, how, tmp_path):
    # The first byte of a code with no version is often a type. This parser takes
    # type 1 and refuses type 2: the code's one line says so, whichever came first.
    cap = _capture(tmp_path, _log(NOVER, bytes([first]) + b"\x00" * 19) * 5,
                   _log(NOVER, bytes([3 - first]) + b"\x00" * 19) * 400)
    with _toy(NOVER, "Toy type report — test",
              lambda log_time, data: {"type": 1} if data[0] == 1 else None, **how):
        res = check.run(cap)
        assert census.unknown_versions(res) == []
    assert [(p["version"], p["count"], p["tried"], p["parsed"]) for p in res["parsers"]] == [
        (None, 405, 6, 3)]
    assert _pair_lines(res) == [
        f"  ✗ 0xFE24 v- {405:>8,}  {'Toy type report':<44} parsed some"]


def test_a_code_with_no_version_is_one_line_on_the_capture_check(nover, anyv, tmp_path):
    cap = _capture(tmp_path, _counting(10, 60, nover), _log(anyv, b"\x05" + b"\x00" * 19) * 7)
    res = check.run(cap)
    assert [(p["code"], p["version"], p["count"], p["version_assumed"], p["status"])
            for p in res["parsers"]] == [("0xFE24", None, 60, False, "parsed"),
                                         ("0xFE23", 5, 7, False, "parsed")]
    # "v-" is as wide as the widest label of the check, so the columns stay in line
    assert _pair_lines(res) == [
        f"  ✓ 0xFE24 {'v-':<5} {60:>8,}  {'Toy type report':<44} ",
        f"  ✓ 0xFE23 v0x05 {7:>8,}  {'Toy counter report':<44} "]
    # and the check as saved reads the same when it is opened again
    saved = json.loads(cap.with_suffix(".check.json").read_text())
    assert saved["parsers"][0]["version"] is None and _pair_lines(saved) == _pair_lines(res)
    stopped = ui.live_breakdown(SimpleNamespace(tails={}), SimpleNamespace(key="k"), cap, False)
    assert stopped[-1].label == "2 log code/version pairs, 0 without a parser"


def test_a_check_of_codes_with_no_version_alone_keeps_its_columns(nover, tmp_path):
    res = check.run(_capture(tmp_path, _counting(10, 60, nover)))
    assert _pair_lines(res) == [f"  ✓ 0xFE24 v- {60:>8,}  {'Toy type report':<44} "]


@pytest.mark.parametrize("how", NO_VERSION, ids=["flag", "field"])
def test_a_code_with_no_version_is_never_offered_a_census(how, anyv, tmp_path):
    # Its parser decodes nothing here. That is not "a version the decoder does not
    # know": the check says "records", and no census of a version is offered.
    cap = _capture(tmp_path, _counting(10, 60, NOVER), _log(anyv, b"\x05" + b"\x00" * 19) * 7)
    with _toy(NOVER, "Toy type report — test", lambda log_time, data: None, **how):
        res = check.run(cap)
        pair = res["parsers"][0]
        assert (pair["code"], pair["version"], pair["count"]) == ("0xFE24", None, 60)
        assert pair["status"] == "parser does not decode these records" != census.NOT_DECODED
        line = next(ln for ln in _pair_lines(res) if "0xFE24" in ln)
        assert line.startswith("  ✗ 0xFE24 v- ")
        assert line.endswith(" parser does not decode these records")
        assert census.unknown_versions(res) == []
        # nor from a check that words it the old way, or that was saved before
        # the code was read as having no version (one pair per first byte)
        old = [_pair(NOVER, None, 60, "Toy type report", census.NOT_DECODED,
                     version_assumed=False),
               _pair(NOVER, 7, 6, "Toy type report", census.NOT_DECODED, version_assumed=False)]
        assert census.unknown_versions(_res(old)) == []
        assert not census.censusable(NOVER)
    # a real version is offered as before
    assert census.censusable(anyv)
    us = census.unknown_versions(_res([
        _pair(anyv, 7, 6, "Toy counter report", census.NOT_DECODED, version_assumed=False),
        _pair(anyv, None, 2, "Toy counter report", census.NOT_DECODED, version_assumed=False)]))
    assert us == [census.Unknown(anyv, 7, 6)]
    assert us[0].line.endswith("(version 0x07)")
    assert us[0].report_name == "census-0xFE23-v07.txt"


# ── an 80-column window ──────────────────────────────────────────────────────

def _logging_page(tmp_path, monkeypatch, cap_bytes: bytes):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(lg, "alive", lambda pid: True)
    m = ports.Modem(key="usb:1", bus="USB", vendor="Telit", product="", vid_pid="1bc7:1040",
                    serial="x1", model="LM960A18", firmware="FW1", imei="990000000000001")
    m.ports = [ports.Port("tty", "/dev/ttyDIAG", "00", "ff/ff/ff", "x", "DIAG", "probe")]
    md = ui.Model(scan=lambda: [m], probe_fn=lambda m: None, threads=False)
    md.rescan()
    s = store.open_session(m)
    cap = s.folder / "diag-x-signalling.hdlc"
    cap.write_bytes(cap_bytes)
    lg._state_path(s).write_text(json.dumps(
        {"pid": os.getpid(), "preset": "signalling", "label": "Signalling", "file": str(cap)}))
    md.col, md.sel[1] = 1, ui.ITEMS.index("Logging")
    return md


def test_the_longest_row_is_whole_in_an_80_column_window(tmp_path, monkeypatch):
    # The longest label there is: a u32 version with a name that fills its column,
    # and a row that ends "no parser". The page wraps a row wider than its column.
    md = _logging_page(tmp_path, monkeypatch,
                       _log(U32, V3 + b"\x00" * 16) * 1234 + _log(NOPARSER, b"\x07") * 77)
    cv = ui.TextCanvas(80, 90)
    ui.draw(md, cv)
    width = md.view[1]
    assert width == 27                                   # what 80 columns leave the page
    lines = md.lines()
    assert all(len(ln.left) <= width for ln in lines     # nothing runs off the column
               if ln.right is None and not ln.row.is_action)
    screen = cv.dump()

    def row_text(start: str) -> list[str]:
        row = next(ln.row for ln in lines if ln.left.startswith(start))
        return [ln.left for ln in lines if ln.row is row]

    u32 = row_text("  0xB8B5")
    assert u32[0] == "  0xB8B5 v0x00030000"              # code and version on one line
    name = coverage.pair_name(U32)[:ui.NAME_W - len("0xB8B5 v0x00030000 ")]
    assert " ".join(" ".join(u32).split()).startswith(f"0xB8B5 v0x00030000 {name} ")
    assert "1,234" in " ".join(u32) and "%" in u32[-1]
    for ln in u32:
        assert ln.strip() in screen                      # and it is on the screen
    nop = row_text("✗ 0xFE03")
    assert nop[0].startswith("✗ 0xFE03 v0x07?")
    assert " ".join(" ".join(nop).split()).endswith("% no parser")
    assert "77" in " ".join(nop)
