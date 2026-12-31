"""Pure helpers: walk paths, filter records and keep responses small."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from .errors import DebugError

MAX_RESPONSE = 8000
MISSING = object()
OPS = ("eq", "ne", "contains", "in", "gt", "gte", "lt", "lte", "exists")


def dumps(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}…(+{len(text) - limit} chars)"


def dig(value: Any, path: str) -> Any:
    """Follow a dotted path, opening JSON-encoded strings on the way. Returns MISSING if absent."""
    parts = path.split(".") if path else []
    i = 0
    while i < len(parts):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return MISSING
        if isinstance(value, dict):
            # Longest key first, so keys that contain dots still work.
            for j in range(len(parts), i, -1):
                key = ".".join(parts[i:j])
                if key in value:
                    value, i = value[key], j
                    break
            else:
                return MISSING
        elif isinstance(value, list) and parts[i].isdigit() and int(parts[i]) < len(value):
            value, i = value[int(parts[i])], i + 1
        else:
            return MISSING
    return value


def leaves(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """Every single value as (path, text), with paths that dig() can follow."""
    if isinstance(value, (dict, list)):
        for key, child in value.items() if isinstance(value, dict) else enumerate(value):
            yield from leaves(child, f"{path}.{key}" if path else str(key))
    else:
        yield path, dumps(value)


def excerpts(value: Any, wanted: str, around: int, path: str = "") -> Iterator[str]:
    """Each place where the text occurs, as "path@offset: ...text around it..."."""
    pattern = re.compile(re.escape(wanted), re.IGNORECASE)
    for where, full in leaves(value, path):
        for hit in pattern.finditer(full):
            start, end = max(hit.start() - around, 0), min(hit.end() + around, len(full))
            snippet = ("…" if start else "") + full[start:end] + ("…" if end < len(full) else "")
            yield f"{where}@{start}: {snippet}"


def to_time(value: Any) -> datetime | None:
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _compare(actual: Any, op: str, wanted: Any) -> bool:
    if op == "exists":
        return (actual is not MISSING) == bool(wanted)
    if op == "ne":
        return actual is MISSING or actual != wanted
    if actual is MISSING:
        return False
    if op == "eq":
        return actual == wanted
    if op == "contains":
        return str(wanted).lower() in dumps(actual).lower()
    if op == "in":
        return isinstance(wanted, list) and actual in wanted
    try:
        return {
            "gt": lambda: actual > wanted,
            "gte": lambda: actual >= wanted,
            "lt": lambda: actual < wanted,
            "lte": lambda: actual <= wanted,
        }[op]()
    except TypeError:
        return False


def matcher(where: dict[str, Any] | None):
    """where = {"path": value} or {"path": {"op": value}}; all conditions must hold."""
    conditions = []
    for path, cond in (where or {}).items():
        if isinstance(cond, dict):
            bad = sorted(set(cond) - set(OPS))
            if bad or not cond:
                raise DebugError(f"where.{path}: unknown operator(s) {bad}; use {', '.join(OPS)}")
            conditions += [(path, op, v) for op, v in cond.items()]
        else:
            conditions.append((path, "eq", cond))
    return lambda record: all(_compare(dig(record, p), op, v) for p, op, v in conditions)


def pack(rows: list[str], offset: int, total: int, limit: int = MAX_RESPONSE) -> tuple[str, int | None]:
    """Join as many rows as fit. Returns the text and the next offset, or None when finished."""
    out: list[str] = []
    size = 0
    for row in rows:
        if out and size + len(row) + 1 > limit:
            break
        row = clip(row, limit - 100)
        out.append(row)
        size += len(row) + 1
    end = offset + len(out)
    return "\n".join(out), end if end < total else None


def describe(value: Any) -> str:
    if isinstance(value, dict):
        return f"object, {len(value)} keys, {len(dumps(value))} chars"
    if isinstance(value, list):
        return f"list, {len(value)} items, {len(dumps(value))} chars"
    return f"{type(value).__name__}, {len(dumps(value))} chars"
