"""Entry point: `python3 -m garmin_mcp` starts the server on stdin/stdout."""

from __future__ import annotations

import logging
import os
import sys

from .garmin import GarminClient
from .server import serve


def main() -> None:
    # stdout carries the MCP protocol, so all logging goes to stderr.
    logging.basicConfig(
        stream=sys.stderr,
        level=os.environ.get("GARMIN_MCP_LOG_LEVEL", "WARNING").upper(),
        format="garmin-mcp %(levelname)s %(message)s",
    )
    serve(GarminClient(), sys.stdin, sys.stdout)


if __name__ == "__main__":
    main()
