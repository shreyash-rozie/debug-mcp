"""Always on: list sources, fetch into a snapshot, query it, read one record."""

from __future__ import annotations

import collections
import hashlib
import itertools
import json
import time
from typing import Any

from mcp.server import MCPServer

from .. import runner
from ..config import Source
from ..context import Context, add_tool
from ..errors import DebugError
from ..query import MAX_RESPONSE, MISSING, clip, describe, dig, dumps, excerpts, matcher, pack, to_time

MAX_FOUND = 20
NEEDS_INPUT = 10  # exit code of a script that needs something only a person knows


def parse_output(raw: bytes) -> tuple[str, list[dict], list]:
    """Apply the script contract: a list, an object, or {"records", "summary"?, "allow_values"?}."""
    if not raw.strip():
        raise DebugError("the script printed nothing; it must print JSON (use [] for no records)")
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise DebugError(f"the script's output is not valid JSON: {e}") from None
    summary, allow = "", []
    if (
        isinstance(data, dict)
        and isinstance(data.get("records"), list)
        and set(data) <= {"summary", "records", "allow_values"}
    ):
        allow = data.get("allow_values") or []
        if not isinstance(allow, list):
            raise DebugError("allow_values must be a list of phone numbers")
        summary = data.get("summary") or ""
        summary, data = summary if isinstance(summary, str) else dumps(summary), data["records"]
    records = data if isinstance(data, list) else [data]
    return summary, [r if isinstance(r, dict) else {"value": r} for r in records], allow


def overview(snap: dict) -> str:
    """Describe a snapshot without returning its records."""
    records = snap["records"]
    lines = [f"snapshot {snap['id']} ({snap['kind']}) source={snap['source']} records={len(records)}"]
    if not records:
        lines.append("The script succeeded and returned no records.")
    if snap.get("type_field"):
        counts = collections.Counter(dumps(r.get(snap["type_field"])) for r in records)
        lines.append(f"{snap['type_field']}: " + ", ".join(f"{k}={n}" for k, n in counts.most_common(40)))
    if snap.get("time_field"):
        times = sorted(t for r in records if (t := to_time(dig(r, snap["time_field"]))))
        if times:
            lines.append(f"{snap['time_field']}: {times[0].isoformat()} to {times[-1].isoformat()}")
    fields = collections.Counter(k for r in records for k in r)
    lines.append("fields: " + ", ".join(f"{k}({n})" for k, n in fields.most_common(60)))
    if snap.get("summary"):
        lines.append("summary:\n" + clip(snap["summary"], 3000))
    return clip("\n".join(lines), MAX_RESPONSE)


def fetch(ctx: Context, source: Source, given: dict[str, Any], refresh: bool) -> tuple[dict, bool]:
    values = source.resolve(given)
    argv = source.argv(values)
    key = hashlib.sha256(json.dumps([source.name, argv, ctx.config.redactor.rules]).encode()).hexdigest()
    if not refresh and (cached := ctx.store.find_cached(key)):
        return cached, True
    done = runner.run(argv, ctx.config.root, source.timeout_s)
    redact = ctx.config.redactor
    if done.timed_out:
        raise DebugError(f"FETCH FAILED: the script did not finish in {source.timeout_s:g}s")
    if done.too_big:
        raise DebugError("FETCH FAILED: the script printed more than 50 MB; narrow its parameters")
    if done.code != 0:
        reason = redact.text(done.stderr.decode(errors="replace")).strip()[-1500:]
        if done.code == NEEDS_INPUT:
            raise DebugError(f"NEEDS INPUT: ask the user, do not guess. Nothing was fetched.\n{reason}")
        raise DebugError(f"FETCH FAILED (exit {done.code}), this does not mean 'no records'.\n{reason}")
    summary, records, allow = parse_output(done.stdout)
    redact = redact.allowing(allow)
    ctx.store.expire()
    snap = ctx.store.add_snapshot(
        redact.data(records),
        kind="observed",
        source=source.name,
        params=redact.data(values),
        key=key,
        type_field=source.type_field,
        time_field=source.time_field,
        summary=redact.text(summary),
    )
    return snap, False


def register(mcp: MCPServer, ctx: Context) -> None:
    config, store = ctx.config, ctx.store

    def debug_sources() -> str:
        """List this project's data sources and parameters, and its probe runners."""
        lines = [f"project {config.project}"]
        for s in config.sources.values():
            lines.append(f"- {s.name}: {s.description}")
            for p in s.params.values():
                rule = "|".join(p.enum) if p.enum else f"/{p.pattern}/"
                default = f" default={p.default}" if p.default is not None else " required"
                lines.append(f"    {p.name}: {rule}{default} {p.description}".rstrip())
        if "probe" in config.components:
            lines.append("probe runners: " + ", ".join(config.runners))
        return "\n".join(lines)

    def debug_fetch(source: str, params: dict[str, Any], refresh: bool = False) -> str:
        """Run a source's script and save the result as a snapshot. Returns an overview, not the records.

        Then use debug_query for matching records. The same parameters reuse the saved snapshot;
        set refresh=true for current data (it creates a new snapshot).
        """
        if source not in config.sources:
            raise DebugError(f"unknown source '{source}'; available: {', '.join(config.sources)}")
        snap, cached = fetch(ctx, config.sources[source], params, refresh)
        age = f"[saved {int(time.time() - snap['created'])}s ago; refresh=true refetches]\n" if cached else ""
        return age + overview(snap)

    def debug_query(
        snapshot: str,
        where: dict[str, Any] | None = None,
        text: str = "",
        since: str = "",
        until: str = "",
        fields: list[str] | None = None,
        limit: int = 20,
        cursor: int = 0,
        max_chars: int = 200,
    ) -> str:
        """Return only the matching records of a snapshot, one per line, each with its reference.

        where: {"path": value} or {"path": {"op": value}}, all must match. ops: eq ne contains in gt gte
        lt lte exists. Paths are dotted ("Result.status") and also open JSON-encoded strings.
        text: case-insensitive search over the whole record; a hit outside the shown part is quoted.
        since/until: ISO times.
        fields: paths to show (default: a short preview of all). max_chars: cut each field at this length.
        """
        snap = store.snapshot(snapshot)
        matches = matcher(where)
        bounds = {}
        for name, raw in (("since", since), ("until", until)):
            if raw:
                if not snap.get("time_field"):
                    raise DebugError("this source has no time_field, so since/until cannot be used")
                bounds[name] = to_time(raw)
                if bounds[name] is None:
                    raise DebugError(f"{name}: '{raw}' is not an ISO time")
        hits = []
        for i, record in enumerate(snap["records"]):
            if not matches(record) or (text and text.lower() not in dumps(record).lower()):
                continue
            if bounds:
                at = to_time(dig(record, snap["time_field"]))
                if at is None or at < bounds.get("since", at) or at > bounds.get("until", at):
                    continue
            hits.append((i, record))
        cursor, limit, max_chars = max(cursor, 0), min(max(limit, 1), 200), min(max(max_chars, 10), 4000)
        rows = []
        for i, record in hits[cursor : cursor + limit]:
            shown = {f: v for f in fields if (v := dig(record, f)) is not MISSING} if fields else record
            row = " | ".join(f"{k}={clip(dumps(v), max_chars)}" for k, v in shown.items())
            if text and text.lower() not in row.lower():
                row += "".join(f" | match {found}" for found in itertools.islice(excerpts(record, text, 80), 1))
            rows.append(f"{snapshot}:{i} {row}")
        body, following = pack(rows, cursor, len(hits))
        head = f"{len(hits)} of {len(snap['records'])} records match"
        if following is not None:
            head += f"; more with cursor={following}"
        return f"{head}\n{body}".rstrip()

    def debug_get(ref: str, path: str = "", offset: int = 0, find: str = "") -> str:
        """Read one record ("<snapshot>:<number>") or one field in it, in chunks of about 8,000 characters.

        A large record without a path returns an outline of its fields. Use path="$" for the full record.
        find: return only the parts around this text (any case), each as path@offset, instead of the whole value.
        """
        _, record = store.record(ref)
        value = record if path in ("", "$") else dig(record, path)
        if value is MISSING:
            raise DebugError(f"no '{path}' in {ref}; top-level fields: {', '.join(record)}")
        if find:
            found = list(excerpts(value, find, 300, "" if path == "$" else path))
            body, following = pack(found[:MAX_FOUND], 0, len(found))
            more = "; only the first are shown, so search for a longer text" if following is not None else ""
            return f"{len(found)} matches in {ref}{more}\n{body}".rstrip()
        full = dumps(value)
        if not path and len(full) > MAX_RESPONSE:
            rows = [f"{k}: {describe(v)}: {clip(dumps(v), 80)}" for k, v in record.items()]
            return f"{ref} is {len(full)} chars; outline:\n" + pack(rows, 0, len(rows))[0]
        offset = max(offset, 0)
        chunk = full[offset : offset + MAX_RESPONSE]
        end = offset + len(chunk)
        more = f"\n[{end} of {len(full)} chars; continue with offset={end}]" if end < len(full) else ""
        return chunk + more

    add_tool(mcp, debug_sources, read_only=True)
    add_tool(mcp, debug_fetch, read_only=False)
    add_tool(mcp, debug_query, read_only=True)
    add_tool(mcp, debug_get, read_only=True)
