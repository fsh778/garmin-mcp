"""MCP over stdio: newline-delimited JSON-RPC 2.0, only the parts a tools server needs.

Spec: https://modelcontextprotocol.io/specification
"""

from __future__ import annotations

import json
import logging
from typing import IO, Any, Optional

from . import __version__
from . import tools as _tools  # noqa: F401  (importing registers the tools)
from .garmin import GarminError
from .registry import TOOLS, ToolInputError

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE_BYTES = 1024 * 1024
MAX_RESULT_CHARS = 200_000

INSTRUCTIONS = (
    "Read-only access to the user's own Garmin Connect data (activities, per-activity "
    "heart rate/power/pace over time, HRV, sleep, Body Battery, daily summaries, heart "
    "rate zones, VO2 max). Date ranges are limited to 31 days per call; start with "
    "list_activities and the recovery tools, and use get_activity_timeseries to look "
    "inside one activity."
)

_LOG = logging.getLogger(__name__)


def _ok(request_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _err(request_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_result(text: str, is_error: bool = False) -> dict:
    result = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def call_tool(garmin, name: Any, arguments: Any) -> dict:
    tool = TOOLS.get(name) if isinstance(name, str) else None
    if tool is None:
        return _tool_result(f"Unknown tool: {name}", is_error=True)
    try:
        args = tool.parse_arguments(arguments)
        data = tool.handler(garmin, **args)
    except (ToolInputError, GarminError) as error:
        return _tool_result(str(error), is_error=True)
    except Exception:  # never leak internals to the client; details go to stderr
        _LOG.exception("Tool %s failed", name)
        return _tool_result("Internal error in garmin-mcp (see the server log).", is_error=True)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "\n[truncated: ask for a shorter date range]"
    return _tool_result(text)


def handle(garmin, message: Any) -> Optional[dict]:
    """Handle one JSON-RPC message; return the response, or None for notifications."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _err(None, -32600, "Invalid request")
    method = message.get("method")
    request_id = message.get("id")
    if "id" not in message:  # notification, e.g. notifications/initialized
        return None
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _err(request_id, -32602, "Invalid params")

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return _ok(request_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "garmin-mcp", "version": __version__},
            "instructions": INSTRUCTIONS,
        })
    if method == "ping":
        return _ok(request_id, {})
    if method == "tools/list":
        return _ok(request_id, {"tools": [t.describe() for t in TOOLS.values()]})
    if method == "tools/call":
        return _ok(request_id, call_tool(garmin, params.get("name"), params.get("arguments")))
    return _err(request_id, -32601, f"Method not found: {method}")


def serve(garmin, stdin: IO[str], stdout: IO[str]) -> None:
    """Read requests line by line from stdin and write responses to stdout."""
    for line in stdin:
        if not line.strip():
            continue
        if len(line) > MAX_LINE_BYTES:
            response = _err(None, -32600, "Request too large")
        else:
            try:
                message = json.loads(line)
            except ValueError:
                response = _err(None, -32700, "Parse error")
            else:
                response = handle(garmin, message)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()
