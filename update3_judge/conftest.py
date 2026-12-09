"""Lets the J1 tests reuse the E1 scheduler from update2_extend without packaging it."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "update2_extend"))
