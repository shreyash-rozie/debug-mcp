"""Optional: run real project code on dummy data, isolated, with action functions blocked."""

from __future__ import annotations

import copy
import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

from .. import runner, sandbox
from ..context import Context, add_tool
from ..errors import DebugError
from ..query import MAX_RESPONSE, MISSING, clip, dig, dumps
from ..store import new_id

MAX_INPUTS = 6
STUBBING = re.compile(r"\b(?:patch|setattr|Mock|MagicMock|AsyncMock|sys\.modules)\b")


def code_state(root: Path, paths: tuple[Path, ...]) -> str:
    """Commit plus a hash of uncommitted changes, so a before/after pair can be told apart."""

    def git(*args: str) -> bytes | None:
        done = runner.run(["git", *args], root, 20)
        return done.stdout if done.code == 0 and not done.timed_out and not done.too_big else None

    head = git("rev-parse", "--short=12", "HEAD")
    if head is None:
        return "no git commit"
    scope = ["--", *map(str, paths)]
    changes = git("diff", "--no-ext-diff", "--no-textconv", "HEAD", *scope)
    untracked = git("ls-files", "-z", "--others", "--exclude-standard", "--full-name", *scope)
    top = git("rev-parse", "--show-toplevel")
    if changes is None or untracked is None or top is None:
        return f"{head.decode().strip()} (uncommitted changes unknown)"
    digest = hashlib.sha256(changes)
    for name in sorted(filter(None, untracked.split(b"\0"))):
        digest.update(name)
        try:
            digest.update((Path(top.decode().strip()) / name.decode()).read_bytes())
        except (OSError, UnicodeDecodeError):
            continue
    clean = not changes and not untracked
    return head.decode().strip() + (" clean" if clean else f" +changes:{digest.hexdigest()[:12]}")


def _set(target: Any, path: str, value: Any) -> None:
    parts = path.split(".")
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    if isinstance(target, list):
        target[int(parts[-1])] = value
    else:
        target[parts[-1]] = value


def build_inputs(ctx: Context, raw: list[dict[str, Any]]) -> list[dict]:
    if not 1 <= len(raw) <= MAX_INPUTS:
        raise DebugError(f"give 1 to {MAX_INPUTS} inputs")
    out = []
    for item in raw:
        name = item.get("name")
        if not isinstance(name, str) or not name or name in {o["name"] for o in out}:
            raise DebugError("every input needs its own 'name'")
        if ("data" in item) == ("from" in item):
            raise DebugError(f"input '{name}': give either 'data' or 'from'")
        extra = set(item) - {"name", "data", "from", "path", "set"}
        if extra:
            raise DebugError(f"input '{name}': unknown keys {sorted(extra)}")
        data = copy.deepcopy(item.get("data"))
        if "from" in item:
            _, record = ctx.store.record(item["from"])
            data = dig(record, item.get("path", ""))
            if data is MISSING:
                raise DebugError(f"input '{name}': no '{item['path']}' in {item['from']}")
        for path, value in (item.get("set") or {}).items():
            try:
                _set(data, path, value)
            except (KeyError, IndexError, TypeError, ValueError):
                raise DebugError(f"input '{name}': cannot set '{path}'") from None
        out.append({"name": name, "data": data})
    return out


def run(ctx: Context, probe: dict) -> dict:
    spec = ctx.config.runners.get(probe["runner"])
    if not spec:
        raise DebugError(f"unknown runner '{probe['runner']}'; available: {', '.join(ctx.config.runners)}")
    root = ctx.config.root
    state = code_state(root, spec.import_paths)
    # One process per input: no shared state, and one blocked input does not hide the others.
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda i: sandbox.run_probe(spec, root, probe["code"], i["data"]), probe["inputs"]))
    if code_state(root, spec.import_paths) != state:
        raise DebugError("the code changed while the probe was running; run it again")
    # The code receives its input unchanged; only what is saved and shown is masked.
    raw = [{"input_name": i["name"], "input": i["data"], **r} for i, r in zip(probe["inputs"], results)]
    mask = ctx.config.redactor.data
    records = [{k: v if k in ("input_name", "status", "blocked") else mask(v) for k, v in r.items()} for r in raw]
    return ctx.store.add_snapshot(
        records,
        masked=records != raw,
        kind="simulated",
        source=f"probe:{probe['id']}",
        code_state=state,
        type_field="status",
        time_field=None,
        stubs=probe["stubs"],
    )


def report(probe: dict, snap: dict) -> str:
    lines = [
        f"probe {probe['id']} -> snapshot {snap['id']} (simulated) runner={probe['runner']} code={snap['code_state']}",
        f"expected if the theory is right: {probe['expect_if_right']}",
        f"expected if it is wrong: {probe['expect_if_wrong']}",
        "stubbed: " + (", ".join(probe["stubs"]) or "nothing declared"),
    ]
    if not probe["stubs"] and STUBBING.search(probe["code"]):
        lines.append("WARNING: the code appears to replace something, but no stubs were declared")
    if snap.get("masked"):
        lines.append("note: some values below were masked after the run; the code itself received the real input")
    each = (MAX_RESPONSE - 2000) // len(snap["records"])
    for i, r in enumerate(snap["records"]):
        head = f"{snap['id']}:{i} [{r['input_name']}] {r['status']}"
        if r["status"] == "ok":
            body = dumps(r["result"])
        elif r["status"] == "blocked":
            b = r["blocked"]
            body = (
                f"{b['function']} was NOT run: {b['reason']}. Called from: {' <- '.join(b['called_from'])}. "
                "Do not work around this: use the logged arguments and result, or probe the code around it."
            )
        else:
            body = f"{r.get('exception', '')} {r.get('message', '')}\n{r.get('traceback', '')}".strip()
        if r.get("output"):
            body += f"\noutput: {r['output']}"
        lines.append(f"{head}\n{clip(body, each)}")
    return "\n".join(lines)


def register(mcp: MCPServer, ctx: Context) -> None:
    def debug_probe(
        runner: str = "",
        code: str = "",
        inputs: list[dict[str, Any]] | None = None,
        expect_if_right: str = "",
        expect_if_wrong: str = "",
        stubs: list[str] | None = None,
        rerun: str = "",
    ) -> str:
        """Test an assumption by running real project code on dummy data, in isolation.

        code: Python that imports the real function and defines `def probe(data)` (or async) returning JSON.
        inputs: [{"name": "suspect", "data": ...}, {"name": "control", "data": ...}]. Instead of data, use
        {"from": "<snapshot>:<n>", "path": "...", "set": {"field": value}} to alter a saved record.
        expect_if_right / expect_if_wrong: say both before running. stubs: list everything you replaced.
        rerun: a probe id, to repeat it unchanged after a fix; then use debug_compare with
        match_on="input_name".

        No network, credentials or writes. Functions that take actions (book, create, cancel, update, send,
        pay...) never run, even with dummy data. Probe validation, parsing and formatting instead.
        """
        if rerun:
            if code or inputs:
                raise DebugError("rerun repeats the saved probe unchanged; do not pass code or inputs")
            probe = ctx.store.read("probes", rerun)
        else:
            if not code.strip() or not expect_if_right.strip() or not expect_if_wrong.strip():
                raise DebugError("code, expect_if_right and expect_if_wrong are required")
            if expect_if_right.strip() == expect_if_wrong.strip():
                raise DebugError("the two expectations are the same, so this probe cannot tell the theories apart")
            redact = ctx.config.redactor
            if redact.has_secret(code) or redact.has_secret(dumps(inputs or [])):
                raise DebugError("the probe looks like it contains a secret; use a dummy value")
            probe = {
                "id": new_id("p"),
                "created": time.time(),
                "runner": runner,
                "code": code,
                "inputs": build_inputs(ctx, inputs or []),
                "expect_if_right": redact.text(expect_if_right),
                "expect_if_wrong": redact.text(expect_if_wrong),
                "stubs": stubs or [],
            }
        snap = run(ctx, probe)
        if not rerun:
            ctx.store.write("probes", probe["id"], probe)
        return report(probe, snap)

    add_tool(mcp, debug_probe, read_only=False)
