"""Tool registry: declare a tool with one decorator, get schema + validation for free.

Example (see tools.py for real ones):

    @tool("Daily stress for a date range.", params=DATE_RANGE)
    def get_stress(garmin, start_date, end_date):
        return garmin.get(f"/usersummary-service/stats/stress/daily/{start_date}/{end_date}")
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional


class ToolInputError(Exception):
    """Bad arguments from the client. The message is shown to the model."""


@dataclass(frozen=True)
class Param:
    """One tool argument. `kind` is "date", "integer" or "string"."""

    kind: str
    description: str
    required: bool = False
    default: Any = None
    minimum: Optional[int] = None
    maximum: Optional[int] = None
    pattern: Optional[str] = None  # for strings: full-match regex

    def schema(self) -> dict:
        if self.kind == "date":
            out = {"type": "string", "format": "date", "description": f"{self.description} (YYYY-MM-DD)"}
        elif self.kind == "integer":
            out = {"type": "integer", "description": self.description}
            if self.minimum is not None:
                out["minimum"] = self.minimum
            if self.maximum is not None:
                out["maximum"] = self.maximum
        elif self.kind == "string":
            out = {"type": "string", "description": self.description}
            if self.pattern:
                out["pattern"] = f"^(?:{self.pattern})$"
        else:  # pragma: no cover - programming error
            raise ValueError(f"unknown param kind {self.kind!r}")
        if self.default is not None:
            out["default"] = self.default
        return out

    def parse(self, name: str, value: Any) -> Any:
        if self.kind == "date":
            if not isinstance(value, str):
                raise ToolInputError(f"{name} must be a date string like 2026-12-04.")
            try:
                return dt.date.fromisoformat(value)
            except ValueError:
                raise ToolInputError(f"{name} must be a date like 2026-12-04.") from None
        if self.kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ToolInputError(f"{name} must be a whole number.")
            if self.minimum is not None and value < self.minimum:
                raise ToolInputError(f"{name} must be at least {self.minimum}.")
            if self.maximum is not None and value > self.maximum:
                raise ToolInputError(f"{name} must be at most {self.maximum}.")
            return value
        if not isinstance(value, str):
            raise ToolInputError(f"{name} must be a string.")
        if self.pattern and not re.fullmatch(self.pattern, value):
            raise ToolInputError(f"{name} has an invalid format.")
        return value


@dataclass
class Tool:
    name: str
    description: str
    params: Dict[str, Param]
    handler: Callable[..., Any]
    validate: Optional[Callable[[dict], None]] = field(default=None)

    def describe(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": {n: p.schema() for n, p in self.params.items()},
                "required": [n for n, p in self.params.items() if p.required],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": True},
        }

    def parse_arguments(self, raw: Any) -> dict:
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ToolInputError("Arguments must be an object.")
        unknown = set(raw) - set(self.params)
        if unknown:
            raise ToolInputError(f"Unknown argument(s): {', '.join(sorted(unknown))}.")
        args = {}
        for name, param in self.params.items():
            if name in raw and raw[name] is not None:
                args[name] = param.parse(name, raw[name])
            elif param.required:
                raise ToolInputError(f"Missing required argument: {name}.")
            else:
                args[name] = param.default
        if self.validate:
            self.validate(args)
        return args


TOOLS: Dict[str, Tool] = {}


def tool(
    description: str,
    params: Optional[Dict[str, Param]] = None,
    name: Optional[str] = None,
    validate: Optional[Callable[[dict], None]] = None,
) -> Callable:
    """Register a function as an MCP tool. It is called as handler(garmin, **args)."""

    def register(func: Callable) -> Callable:
        tool_name = name or func.__name__
        if tool_name in TOOLS:
            raise ValueError(f"duplicate tool name {tool_name!r}")
        TOOLS[tool_name] = Tool(tool_name, description, dict(params or {}), func, validate)
        return func

    return register
