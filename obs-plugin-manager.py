#!/usr/bin/env python3
"""Compatibility entry point; prefer ``uv run obs-plugin-manager``."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from obs_plugin_manager.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
