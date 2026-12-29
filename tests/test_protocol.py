"""Talk to the real server process over stdio, using the example project."""

import asyncio
import os
import re
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from debug_mcp import sandbox

EXAMPLE = Path(__file__).parents[1] / "examples" / "shop" / "debug-mcp.toml"


def talk(config, steps):
    async def go():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "debug_mcp.server", "--config", str(config)],
            env=dict(os.environ),
        )
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            init = await session.initialize()
            return await steps(session, init)

    return asyncio.run(go())


async def call(session, name, _fails=False, **args):
    result = await session.call_tool(name, args)
    text = "".join(c.text for c in result.content)
    assert result.is_error == _fails, text
    assert result.structured_content is None and len(text) <= 9000
    return text


def test_only_enabled_components_are_registered(tmp_path):
    (tmp_path / "c.toml").write_text('project="t"\ncomponents=["compare"]\n[sources.a]\ncommand=["true"]')

    async def steps(session, init):
        assert "debug_probe" not in init.instructions and len(init.instructions) < 4096
        tools = {t.name: t for t in (await session.list_tools()).tools}
        assert set(tools) == {"debug_sources", "debug_fetch", "debug_query", "debug_get", "debug_compare"}
        assert tools["debug_query"].annotations.read_only_hint and not tools["debug_fetch"].annotations

    talk(tmp_path / "c.toml", steps)


@pytest.mark.skipif(sandbox.unavailable_reason() is not None, reason="no sandbox here")
def test_full_investigation():
    async def steps(s, init):
        assert "order" in await call(s, "debug_sources")
        good = await call(s, "debug_fetch", source="order", params={"order_id": "A-1"})
        bad = await call(s, "debug_fetch", source="order", params={"order_id": "A-2"})
        assert "+1416" not in bad
        good_id, bad_id = (re.search(r"snapshot (s\w+)", t)[1] for t in (good, bad))
        assert "FETCH FAILED" in await call(s, "debug_fetch", True, source="order", params={"order_id": "ZZ"})
        assert "no records" in await call(s, "debug_fetch", source="order", params={"order_id": "NONE"})

        found = await call(
            s, "debug_query", snapshot=bad_id, where={"result.total": {"gt": 90}}, fields=["result.total"]
        )
        assert found.splitlines() == ["1 of 3 records match", f"{bad_id}:2 result.total=100.0"]
        late = await call(s, "debug_query", snapshot=bad_id, since="2026-01-05T10:00:01Z")
        assert late.startswith("2 of 3")
        assert "10 %" in await call(s, "debug_get", ref=f"{bad_id}:1", path="input.code")
        assert "10 %" in await call(s, "debug_compare", a=good_id, b=bad_id, match_on="type")

        code = "from shop.pricing import total_after_discount\ndef probe(d): return total_after_discount(100, d)"
        ran = await call(
            s, "debug_probe", runner="shop", code=code,
            inputs=[{"name": "suspect", "data": "10 %"}, {"name": "control", "data": "10%"}],
            expect_if_right="suspect stays 100", expect_if_wrong="both 90",
        )  # fmt: skip
        assert re.search(r"\[suspect\] ok\n100\n", ran) and re.search(r"\[control\] ok\n90.0", ran)
        probe_id, sim_id = re.search(r"probe (p\w+) -> snapshot (s\w+)", ran).groups()
        again = re.search(r"snapshot (s\w+)", await call(s, "debug_probe", rerun=probe_id))[1]
        assert "2 matched records are identical" in await call(
            s, "debug_compare", a=sim_id, b=again, match_on="input_name"
        )

        case = re.search(r"c\w{10}", await call(s, "debug_case", action="open", text="wrong total"))[0]
        await call(s, "debug_case", action="hypothesis", case=case, text="space breaks the discount code")
        h = {"case": case, "hypothesis": "H1"}
        await call(s, "debug_case", True, action="evidence", **h, ref=f"{bad_id}:2", quote="total: 999")
        await call(s, "debug_case", action="evidence", **h, ref=f"{sim_id}:0", quote="10 %", text="ignored")
        refused = await call(s, "debug_case", True, action="status", **h, status="confirmed")
        assert "observed" in refused and "disproved" in refused
        await call(s, "debug_case", action="evidence", **h, ref=f"{bad_id}:1", quote="10 %", text="real input")
        await call(s, "debug_case", action="check", **h, ref=f"{good_id}:1", quote="10%", text="no space, works")
        await call(s, "debug_case", action="status", **h, status="confirmed")
        assert "H1 [CONFIRMED]" in await call(s, "debug_case", action="report", case=case)
        assert case in await call(s, "debug_case", action="list")

    talk(EXAMPLE, steps)
