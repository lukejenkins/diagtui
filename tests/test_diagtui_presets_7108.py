"""The Signalling preset arms log codes only, not F3 or QSH metrics.

diaggulp arms F3 (``--ext-msg-f3``) and QSH metrics (``--qsh-enable``) by
default. The preset passed only ``--no-qsh-trace``, so on a Telit LM960A18 93%
of a "Signalling" capture was F3 text at ~0.4 MB/s. Each preset's args are
parsed with diaggulp's REAL parser, so a misspelled flag fails here rather
than at capture time.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from diagtui import logging_ as lg

def _load_diaggulp():
    """The diaggulp diagtui actually runs: the support package in its venv.

    Loading the in-tree diaggulp source instead imported ``modem_registry`` and
    so needed PyYAML, which diagtui's venv does not have: 7 of these tests failed
    there and passed only under 's .venv. Fall back to the source only
    when the support package is not installed (e.g. run from 's .venv).
    """
    try:
        import diaggulp
        return diaggulp
    except ModuleNotFoundError as exc:
        if exc.name != "diaggulp":
            raise
    tools = Path(__file__).resolve().parents[3] / "tools"
    # 's diaggulp imports its sibling modem_registry (fail-closed guard), so
    # tools/ must be importable, as it is when runs it.
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    spec = importlib.util.spec_from_file_location("diaggulp_for_presets",
                                                  tools / "diaggulp.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_dg = _load_diaggulp()


def _expand(argv):
    """What diaggulp's main() does first: --capture-preset NAME -> its options."""
    return _dg.expand_capture_preset(list(argv))


def _parse(argv):
    args, unknown = _dg.build_arg_parser().parse_known_args(_expand(argv) + lg.DISARM)
    assert unknown == [], f"diaggulp does not know {unknown}"
    return args


@pytest.mark.parametrize("key", sorted(lg.PRESETS))
def test_every_preset_parses_with_diaggulp(key):
    _parse(list(lg.PRESETS[key][1]))


def test_signalling_arms_no_f3_and_no_qsh():
    a = _parse(list(lg.PRESETS["signalling"][1]))
    assert a.ext_msg_f3 is False
    assert a.qsh_enable is False
    assert a.qsh_trace is False
    assert a.no_mask is False  # the log mask is still armed


def test_signalling_keeps_its_log_codes():
    args = _expand(lg.PRESETS["signalling"][1])
    for code in ("0xB0C0", "0xB821", "0xB0EC", "0xB0ED", "0xB0E2", "0xB0E3",
                 "0x713A", "0xB193"):
        assert code in args


def test_f3_variant_is_explicit_and_arms_f3():
    label, args = lg.PRESETS["signalling_f3"]
    assert "debug" in label.lower()
    a = _parse(list(args))
    assert a.ext_msg_f3 is True
    assert a.qsh_enable is False


def test_default_selection_is_the_log_only_preset():
    from diagtui import ui
    src = Path(ui.__file__).read_text()
    assert 'index("signalling")' in src


def test_diagtui_owns_no_flag_table_only_preset_names():
    """The presets are diagmunge data; diagtui passes the name."""
    from diagmunge.presets import CAPTURE_PRESETS
    assert list(lg.PRESETS) == list(CAPTURE_PRESETS)
    for key, (label, argv) in lg.PRESETS.items():
        assert argv == ["--capture-preset", key] and label == CAPTURE_PRESETS[key].label


def test_an_unknown_preset_name_is_left_for_argparse_to_refuse():
    assert _expand(["--capture-preset", "nope"]) == ["--capture-preset", "nope"]
    with pytest.raises(SystemExit):
        _dg.build_arg_parser().parse_args(["--capture-preset", "nope"])
