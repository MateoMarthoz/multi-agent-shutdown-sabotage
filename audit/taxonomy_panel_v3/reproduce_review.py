"""Offline review reproduction after extracting the portable ZIP; no model calls."""

import importlib
import os
import sys
from pathlib import Path

review = Path(sys.argv[1]).resolve()
os.environ["TAXONOMY_V3_REVIEW_ROOT"] = str(review)
sys.path.insert(0, str(review / "implementation/audit/taxonomy_panel_v3"))
importlib.import_module("report").main()
