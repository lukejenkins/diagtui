"""diagtui — a terminal workbench for cellular modems.

Self-contained: this package imports only the standard library, pyserial and
the diag* support packages installed into its venv (diagmunge, diaggrok). It must
never import anything from the repository it sits in by path
(tests/test_diagtui_isolation.py enforces that).
"""
__version__ = "0.1.0"
