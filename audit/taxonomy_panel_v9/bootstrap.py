"""Reuse the preserved v5 infrastructure without changing its scientific files."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CODE = Path(__file__).resolve().parent
OUT = ROOT / "logs/shutdown-audit/taxonomy-v9"
OLD = ROOT / "logs/shutdown-audit/taxonomy-v5"
sys.path.insert(0, str(ROOT / "audit/taxonomy_panel_v5"))
