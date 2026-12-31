"""Optional: hypotheses whose evidence the server has checked against saved records."""

from __future__ import annotations

import json
import time
from typing import Any, Literal

from mcp.server import MCPServer

from ..context import Context, add_tool
from ..errors import DebugError
from ..query import MAX_RESPONSE, clip
from ..store import new_id

MIN_QUOTE = 3


def _leaves(value: Any):
    if isinstance(value, dict):
        for v in value.values():
            yield from _leaves(v)
    elif isinstance(value, list):
        for v in value:
            yield from _leaves(v)
    elif isinstance(value, str):
        yield value


def quote_in_record(quote: str, record: dict) -> bool:
    if any(quote in leaf for leaf in _leaves(record)):
        return True
    return any(quote in json.dumps(record, ensure_ascii=False, separators=seps) for seps in ((",", ":"), (", ", ": ")))


def cite(ctx: Context, case: dict, ref: str, quote: str) -> dict:
    if len(quote.strip()) < MIN_QUOTE:
        raise DebugError(f"quote at least {MIN_QUOTE} characters, copied exactly from the record")
    snap, record = ctx.store.record(ref)
    if not quote_in_record(quote, record):
        raise DebugError(f"rejected: that quote is not in {ref}. Read it with debug_get and copy it exactly")
    if snap["id"] not in case["snapshots"]:
        case["snapshots"].append(snap["id"])  # cited snapshots do not expire
    return {"ref": ref.strip(), "quote": quote, "kind": snap["kind"], "source": snap["source"]}


def confirm_problems(h: dict) -> list[str]:
    problems = []
    if not any(e["stance"] == "for" and e["kind"] == "observed" for e in h["evidence"]):
        problems.append("no supporting evidence from real (observed) data; a probe only shows it can happen")
    if not any(c["outcome"] == "survived" for c in h["checks"]):
        problems.append("no check that could have disproved it")
    if any(c["outcome"] == "disproved" for c in h["checks"]):
        problems.append("a check disproved it")
    if any(e["stance"] == "against" for e in h["evidence"]) and not h.get("note"):
        problems.append("there is evidence against it; explain that evidence in 'text'")
    return problems


def render(case: dict) -> str:
    lines = [f"CASE {case['id']}: {case['title']}"]
    for h in case["hypotheses"]:
        lines.append(f"\n{h['id']} [{h['status'].upper()}] {h['text']}")
        if h.get("note"):
            lines.append(f"  note: {h['note']}")
        for e in h["evidence"]:
            lines.append(f'  {e["stance"]} ({e["kind"]}, {e["ref"]}): "{clip(e["quote"], 300)}" {e["text"]}')
        for c in h["checks"]:
            lines.append(f'  check {c["outcome"]} ({c["kind"]}, {c["ref"]}): {c["text"]} "{clip(c["quote"], 300)}"')
        if h["status"] == "open" and (missing := confirm_problems(h)):
            lines.append("  not confirmed: " + "; ".join(missing))
    lines.append("\nStill untested:")
    lines += [f"  - {u}" for u in case["untested"]] or ["  - nothing recorded"]
    lines.append("\nThe server checked that every quote is real. It did not check the reasoning.")
    return clip("\n".join(lines), MAX_RESPONSE)


def register(mcp: MCPServer, ctx: Context) -> None:
    store, redact = ctx.store, ctx.config.redactor

    def debug_case(
        action: Literal["open", "hypothesis", "evidence", "check", "status", "untested", "report", "list"],
        case: str = "",
        hypothesis: str = "",
        text: str = "",
        ref: str = "",
        quote: str = "",
        stance: Literal["for", "against"] = "for",
        outcome: Literal["survived", "disproved"] = "survived",
        status: Literal["open", "confirmed", "rejected"] = "open",
    ) -> str:
        """Track root-cause theories with evidence the server verifies.

        open: text=the symptom. hypothesis: case, text. evidence: case, hypothesis, stance, ref
        ("<snapshot>:<n>"), quote (exact text from that record), text=why it matters.
        check: something that could have disproved the hypothesis: text, outcome, ref, quote.
        status: confirmed needs observed supporting evidence and a survived check; text=note.
        untested: text=what is not verified. report: the whole case. list: all cases.
        """
        text = redact.text(text).strip()
        hypothesis = hypothesis.strip().upper()
        if action == "list":
            return "\n".join(f"{c['id']}: {c['title']}" for c in store.all("cases")) or "no cases"
        with store.lock:
            if action == "open":
                if not text:
                    raise DebugError("text is required: describe the symptom")
                doc = {"id": new_id("c"), "created": time.time(), "title": text}
                doc |= {"hypotheses": [], "untested": [], "snapshots": []}
                store.write("cases", doc["id"], doc)
                return f"opened case {doc['id']}"
            doc = store.read("cases", case)
            if action == "report":
                return render(doc)
            if action in ("hypothesis", "untested", "check") and not text:
                raise DebugError(f"text is required for {action}")
            if action == "hypothesis":
                entry = {"id": f"H{len(doc['hypotheses']) + 1}", "text": text, "status": "open"}
                doc["hypotheses"].append(entry | {"evidence": [], "checks": []})
                reply = f"added {entry['id']}"
            elif action == "untested":
                doc["untested"].append(text)
                reply = "noted as untested"
            else:
                h = next((h for h in doc["hypotheses"] if h["id"] == hypothesis), None)
                if h is None:
                    raise DebugError(f"no hypothesis '{hypothesis}' in {case}")
                if action == "status":
                    h["note"] = text or h.get("note", "")
                    if status == "confirmed" and (problems := confirm_problems(h)):
                        raise DebugError("cannot confirm: " + "; ".join(problems))
                    h["status"] = status
                    reply = f"{hypothesis} is {status}"
                else:
                    found = cite(ctx, doc, ref, quote)
                    if action == "evidence":
                        h["evidence"].append({**found, "stance": stance, "text": text})
                    else:
                        h["checks"].append({**found, "outcome": outcome, "text": text})
                    reply = f"quote verified in {ref} ({found['kind']}); recorded for {hypothesis}"
                    if h["status"] == "confirmed" and (problems := confirm_problems(h)):
                        h["status"] = "open"
                        reply += f". {hypothesis} is open again: " + "; ".join(problems)
            store.write("cases", doc["id"], doc)
            return reply

    add_tool(mcp, debug_case, read_only=False)
