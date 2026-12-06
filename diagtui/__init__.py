"""diagtui — a terminal workbench for cellular modems.

Self-contained: this package imports only the standard library, pyserial and
the diag* support packages installed into its venv (diagmunge, diaggrok). It must
never import anything from the repository it sits in by path
(tests/test_diagtui_isolation.py enforces that).
"""
#: The one copy of the version. pyproject.toml reads it (dynamic), so bump it
#: here at release time and nowhere else.
__version__ = "2026.11.28"
