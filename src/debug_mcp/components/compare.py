"""Optional: differences between two snapshots."""

from __future__ import annotations

import collections
from typing import Any

from mcp.server import MCPServer

from ..context import Context, add_tool
from ..errors import DebugError
from ..query import MISSING, clip, dig, dumps, pack


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    out: dict[str, Any] = {}
    for k, v in items:
        path = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, (dict, list)) and v:
            out.update(flatten(v, path))
        else:
            out[path] = v
    return out


def _show(value: Any, side: dict[str, Any], path: str) -> str:
    if value is MISSING:
        # A list or object that has content is listed by its items, not as itself.
        return "(has items)" if any(p.startswith(path + ".") for p in side) else "(absent)"
    return clip(dumps(value), 150) if value != "" else '""'


def diff(a: dict, b: dict, ignore: set[str]) -> list[str]:
    left, right = flatten(a), flatten(b)
    rows = []
    for path in dict.fromkeys([*left, *right]):
        if any(path == i or path.startswith(i + ".") for i in ignore):
            continue
        old, new = left.get(path, MISSING), right.get(path, MISSING)
        if old is MISSING or new is MISSING or old != new or type(old) is not type(new):
            show = [_show(v, side, path) for v, side in ((old, left), (new, right))]
            rows.append(f"  {path}: {show[0]} -> {show[1]}")
    return rows


def compare(a: dict, b: dict, match_on: str, ignore: set[str]) -> list[str]:
    ra, rb = a["records"], b["records"]
    rows = [f"A={a['id']} ({a['kind']}, {len(ra)} records)  B={b['id']} ({b['kind']}, {len(rb)} records)"]
    if a["source"] != b["source"]:
        rows.append(f"note: different sources: {a['source']} and {b['source']}")
    if match_on:
        groups = []
        for records in (ra, rb):
            by_key: dict[str, dict] = {}
            seen: collections.Counter = collections.Counter()
            for r in records:
                if (key := dig(r, match_on)) is not MISSING:
                    seen[dumps(key)] += 1  # repeated keys pair up in order: first with first
                    by_key[f"{dumps(key)}#{seen[dumps(key)]}"] = r
            groups.append(by_key)
        if not groups[0] and not groups[1]:
            raise DebugError(f"no record in either snapshot has '{match_on}'")
        same = 0
        for key in dict.fromkeys([*groups[0], *groups[1]]):
            if key not in groups[0] or key not in groups[1]:
                rows.append(f"{key}: only in {'A' if key in groups[0] else 'B'}")
            elif changes := diff(groups[0][key], groups[1][key], ignore):
                rows += [f"{key}:", *changes]
            else:
                same += 1
        rows.append(f"{same} matched records are identical")
        return rows

    if type_field := a.get("type_field") or b.get("type_field"):
        sequences = [[dumps(r.get(type_field)) for r in records] for records in (ra, rb)]
        ca, cb = map(collections.Counter, sequences)
        changed = [f"  {t}: {ca[t]} -> {cb[t]}" for t in sorted(ca | cb) if ca[t] != cb[t]]
        rows += [f"{type_field} counts that differ:", *(changed or ["  none"])]
        step = next((i for i, (x, y) in enumerate(zip(*sequences)) if x != y), None)
        if step is not None:
            rows.append(f"sequence first differs at record {step}: {sequences[0][step]} vs {sequences[1][step]}")
    fields = [{k for r in records for k in r} - ignore for records in (ra, rb)]
    rows.append(f"fields only in A: {', '.join(sorted(fields[0] - fields[1])) or 'none'}")
    rows.append(f"fields only in B: {', '.join(sorted(fields[1] - fields[0])) or 'none'}")
    if len(ra) == len(rb) == 1:
        rows += ["field differences:", *(diff(ra[0], rb[0], ignore) or ["  none"])]
    return rows


def register(mcp: MCPServer, ctx: Context) -> None:
    def debug_compare(a: str, b: str, match_on: str = "", ignore: list[str] | None = None, cursor: int = 0) -> str:
        """Show what differs between two snapshots, e.g. a failing call (a) and a working one (b).

        Without match_on: type counts, first point where the sequence differs, and field presence.
        With match_on (a field path such as "ToolName", or "input_name" for probe runs): field-by-field
        differences of records that share that value. ignore: paths to skip, such as timestamps.
        """
        rows = compare(ctx.store.snapshot(a), ctx.store.snapshot(b), match_on, set(ignore or []))
        cursor = max(cursor, 0)
        body, following = pack(rows[cursor:], cursor, len(rows))
        return body + (f"\n[more with cursor={following}]" if following is not None else "")

    add_tool(mcp, debug_compare, read_only=True)
