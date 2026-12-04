"""Launcher for Claude Desktop: python3 -I /path/to/garmin-mcp/run_server.py

`-I` (isolated mode) makes Python ignore PYTHON* environment variables and the
user's site-packages, so only this project's code and the standard library load.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from garmin_mcp.__main__ import main  # noqa: E402

main()
