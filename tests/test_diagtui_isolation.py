"""diagtui stands alone: its code imports nothing from the repository it sits in.

diagtui is a front end over library functions in the public diag* packages
(diagmunge, diaggrok, diaggulp). It may import the stdlib, pyserial and those
packages, and nothing else.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

APP_PKG = Path(__file__).resolve().parents[1] / "diagtui"
#: The public diag* packages diagtui calls into.
DIAG_PACKAGES = {"diagmunge", "diaggrok", "diaggulp"}
ALLOWED = {"diagtui", "serial"} | DIAG_PACKAGES
#: Path hacks into a source tree. The name of the repository diagtui is
#: developed in is checked by that repository's carve test instead: this file
#: ships, and the carve scrubs that name from it.
FORBIDDEN_TEXT = ("sys.path.insert", "sys.path.append", "/tools/", "libs/")


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module.split(".")[0])
    return out


def test_only_stdlib_pyserial_diag_packages_and_itself():
    std = set(sys.stdlib_module_names) | {"__future__"}
    for f in sorted(APP_PKG.glob("*.py")):
        bad = _imports(f) - std - ALLOWED
        assert not bad, f"{f.name} imports {sorted(bad)}: not allowed in standalone diagtui"


def test_no_path_hacks_or_repo_paths():
    for f in sorted(APP_PKG.glob("*.py")):
        text = f.read_text()
        for needle in FORBIDDEN_TEXT:
            assert needle not in text, f"{f.name} mentions {needle!r}"


def _subprocess_calls(tree: ast.AST):
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"):
            yield node


def test_no_subprocess_runs_a_python_script():
    """diagtui calls library functions; it never starts a support script or a
    second interpreter and parses its output. External tools (adb) are
    fine."""
    for f in sorted(APP_PKG.glob("*.py")):
        for call in _subprocess_calls(ast.parse(f.read_text())):
            src = ast.unparse(call)
            assert "sys.executable" not in src, f"{f.name}: {src}"
            for const in ast.walk(call):
                if isinstance(const, ast.Constant) and isinstance(const.value, str):
                    assert not const.value.endswith(".py"), f"{f.name}: {src}"
                    assert const.value not in ("python", "python3"), f"{f.name}: {src}"
