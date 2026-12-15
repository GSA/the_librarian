"""Read-only entry point for the MCP ``omission`` lookup (Kata e3ja).

The reader packages (``context_index`` and the like) must never reach the intake ledger's writer lock
(``tests/test_intake_claims.py::LockOrder``). The lookup opens the ledger ``mode=ro`` and takes no lock, so
this module is the one place outside ``tools/intake`` that names it.
"""
from tools.intake.omissions import lookup

__all__ = ["lookup"]
