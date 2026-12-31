import asyncio
import importlib
import json
import os
import re
import time
from pathlib import Path

import pytest

from debug_mcp.components import case as case_mod
from debug_mcp.components.compare import compare, diff
from debug_mcp.components.core import fetch, overview, parse_output
from debug_mcp.config import load
from debug_mcp.errors import DebugError
from debug_mcp.guard import ACTION_VERBS, LEADING_VERBS
from debug_mcp.query import MISSING, dig, matcher, pack
from debug_mcp.redact import Redactor
from debug_mcp.server import blocked_report, build, problems


def get(ctx, refresh=False, **params):
    return fetch(ctx, ctx.config.sources["s"], params, refresh)


def registered(ctx):
    """Call the tools the way the server does, without starting it."""
    tools = {}

    class Mcp:
        def tool(self, **_):
            return lambda fn: tools.setdefault(fn.__name__, fn)

    for name in ("core", "case"):
        importlib.import_module(f"debug_mcp.components.{name}").register(Mcp(), ctx)
    return lambda name, **args: asyncio.run(tools[name](**args))


# -- config ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text, message",
    [
        ("components=[]", "project is required"),
        ('project="t"\ncomponents=["nope"]', "unknown component"),
        ('project="t"\ntypo=1', "unknown setting"),
        ('project="t"\n[sources.a]\ncommand=["x","{y}"]', "must be the same"),
        ('project="t"\n[sources.a]\ncommand=["{y}"]\nparams.y={pattern="."}', "fixed program"),
        ('project="t"\n[sources.a]\ncommand=["x","{y}"]\nparams.y={}', "exactly one"),
        ('project="t"\n[sources.a]\ncommand=["x"]\ntimeout_s=0', "timeout_s"),
        ('project="t"\n[sources.a]\ncommand=["x","--password=hunter2hunter2"]', "secret"),
        ('project="t"\ncomponents=["probe"]', "at least one"),
        ('project="t"\n[runners.r]\npython="p"\nblocked=["fire_it"]', "can never match"),
    ],
)
def test_bad_config(tmp_path, text, message):
    (tmp_path / "c.toml").write_text(text)
    with pytest.raises(DebugError, match=message):
        load(tmp_path / "c.toml")


# -- running scripts ------------------------------------------------------------------------
def test_parameters_cannot_inject(make, tmp_path):
    ctx = make("import sys,json; print(json.dumps([{'argv': sys.argv[1:]}]))")
    nasty = f"$(touch {tmp_path}/pwn); `id` {{x}} 'q' \"z\""
    assert get(ctx, x=nasty)[0]["records"] == [{"argv": [nasty]}]
    assert not (tmp_path / "pwn").exists()
    for bad in ("--raw", "a\0b"):
        with pytest.raises(DebugError):
            get(ctx, x=bad)
    with pytest.raises(DebugError, match="unknown parameter"):
        get(ctx, other="1")


def test_failure_and_empty_are_different(make):
    empty, _ = get(make("print('[]')"))
    assert "succeeded and returned no records" in overview(empty)
    with pytest.raises(DebugError, match="FETCH FAILED.*exit 3") as e:
        get(make("import sys; print('[]'); print('expired login', file=sys.stderr); sys.exit(3)"), True)
    assert "expired login" in str(e.value)
    for script in ("", "print('oops')"):
        with pytest.raises(DebugError):
            get(make(script), True)


def test_timeout_kills_the_whole_group(make):
    script = "import subprocess,time; subprocess.Popen(['sleep','60']); time.sleep(60)"
    start = time.time()
    with pytest.raises(DebugError, match="did not finish"):
        get(make(script, timeout=1))
    assert time.time() - start < 8


def test_output_cap(tmp_path):
    from debug_mcp.runner import run

    done = run(["/usr/bin/yes"], tmp_path, 10, max_stdout=100_000)
    assert done.too_big and len(done.stdout) <= 100_000


def test_stdin_is_closed(make):
    assert get(make("import sys,json; print(json.dumps([sys.stdin.read()]))"))[0]["records"] == [{"value": ""}]


def test_snapshot_reuse_and_refresh(make):
    ctx = make("import time,json; print(json.dumps([{'t': time.time()}]))")
    first, _ = get(ctx)
    again, cached = get(ctx)
    fresh, _ = get(ctx, refresh=True)
    assert cached and again["id"] == first["id"] != fresh["id"]
    assert ctx.store.snapshot(first["id"])["records"] == first["records"]


def test_changed_masking_is_not_served_from_cache(make):
    script = "import json; print(json.dumps([{'name': 'Ann'}]))"
    assert get(make(script))[0]["records"] == [{"name": "Ann"}]
    snap, cached = get(make(script, extra='[redact]\nkeys = ["name"]'))
    assert not cached and snap["records"] == [{"name": "[REDACTED]"}]


def test_check_finds_missing_paths(make):
    ctx = make()
    assert not [p for p in problems(ctx.config) if "not found" in p]
    (ctx.config.root / "src.py").unlink()
    broken = make(extra='[runners.gone]\npython = "nope/python"')
    (broken.config.root / "src.py").unlink()
    text = "\n".join(problems(broken.config))
    assert "script not found: src.py" in text and "runners.gone: not found" in text


def test_is_blocked_report(make):
    ctx = make(extra='blocked = ["*.fire_reminder"]')
    names = ["a.b.fire_reminder", "a.b.create_x", "a.CreateUser.run", "a.b.format_x"]
    assert ["NOT BLOCKED" in r for r in blocked_report(ctx.config, "r", names)] == [False, False, False, True]


def test_readme_lists_every_action_word():
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    assert [w for w in ACTION_VERBS | LEADING_VERBS if f"`{w}`" not in readme] == []


def test_files_are_private(make, cache):
    get(make())
    for p in cache.rglob("*"):
        assert p.stat().st_mode & 0o077 == 0, p


def test_expiry_keeps_cited(make):
    ctx = make()
    old, cited = (ctx.store.add_snapshot([], kind="observed", source="s") for _ in range(2))
    ctx.store.write("cases", "c0000000000", {"created": 1, "snapshots": [cited["id"]]})
    for s in (old, cited):
        os.utime(ctx.store.dir / "snapshots" / f"{s['id']}.json", (1, 1))
    ctx.store.expire()
    ctx.store.snapshot(cited["id"])
    with pytest.raises(DebugError, match="expired"):
        ctx.store.snapshot(old["id"])


def test_ids_cannot_escape(make):
    with pytest.raises(DebugError):
        make().store.read("snapshots", "../../x")


def test_script_contract():
    assert parse_output(b'{"summary":"s","records":[1]}') == ("s", [{"value": 1}], [])
    assert parse_output(b'{"a":1}') == ("", [{"a": 1}], [])
    assert parse_output(b'{"records":[1],"total":9}')[1] == [{"records": [1], "total": 9}]


# -- redaction ------------------------------------------------------------------------------
SECRETS = {
    "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.abcDEF123_-x",
    "bearer": "Bearer abcdef0123456789ABCDEF",
    "aws": "AKIAABCDEFGHIJKLMNOP",
    "openai": "sk-proj-abcdefghijklmnop1234",
    "assign": "password=hunter2hunter2",
    "nested": json.dumps(json.dumps({"api_key": "zzzsecretzzz"})),
    "url": "postgres://admin:s3cretpw@db/x",
    "phone": "call +1 (416) 555-0123 or 4165550199",
}
LEAKS = "eyJzdWIi abcdef0123456789 AKIAABCD abcdefghijklmnop hunter2 zzzsecret s3cretpw 555-0123 4165550199".split()


def test_secrets_never_reach_disk_or_output(make, cache, monkeypatch):
    monkeypatch.setenv("MY_DB_PASSWORD", "plain-looking-value")
    record = {**SECRETS, "idToken": "opaque123", "Phone": 4165550123, "env": "plain-looking-value"}
    ctx = make(f"print({json.dumps({'summary': ' '.join(SECRETS.values()), 'records': [record]})!r})")
    snap, _ = get(ctx)
    seen = overview(snap) + "".join(p.read_text() for p in cache.rglob("*.json"))
    for leak in [*LEAKS, "opaque123", "4165550123", "plain-looking-value"]:
        assert leak not in seen, leak
    with pytest.raises(DebugError) as e:
        get(make(f"import sys; sys.exit({SECRETS['jwt'] + ' ' + SECRETS['assign']!r})"), True)
    assert "eyJzdWIi" not in str(e.value) and "hunter2" not in str(e.value)


def test_redaction_leaves_debug_data_alone():
    data = {
        "InputTokens": 1234,
        "tokens": ["hello"],
        "EventType": "TOKENS_PLAYED",
        "Timestamp": "2026-12-22T10:11:12.345678+00:00",
        "epoch": "1766398272",
        "epoch_ms": 1766398272123,
        "CallSid": "CA0123456789abcdef0123456789abcdef",
        "uuid": "0f8fad5b-d9cb-469f-a165-70867728950e",
        "price": "123.45",
        "note": "token expired",
    }
    assert Redactor().data(data) == data


def test_custom_redaction():
    r = Redactor([r"[\w.]+@[\w.]+"], ["customer_name"])
    assert r.data({"CustomerName": "Ann", "x": "to a@b.co"}) == {
        "CustomerName": "[REDACTED]",
        "x": "to [REDACTED]",
    }


# -- query ----------------------------------------------------------------------------------
def test_paths_and_filters():
    r = {"a": '{"b": [{"c": "FAIL"}]}', "x.y": 1, "n": 5}
    assert dig(r, "a.b.0.c") == "FAIL" and dig(r, "x.y") == 1 and dig(r, "a.q") is MISSING
    assert matcher({"a.b.0.c": "FAIL", "n": {"gte": 5, "lt": 6}})(r)
    assert not matcher({"zz": {"exists": True}})(r)
    assert not matcher({"a": {"gt": 5}})(r)  # mismatched types do not crash
    with pytest.raises(DebugError):
        matcher({"n": {"regex": "."}})


def test_paging_returns_every_row_once():
    rows, seen, offset = [f"{i} " + "x" * 900 for i in range(40)], [], 0
    while offset is not None:
        body, offset = pack(rows[offset:], offset, len(rows))
        assert len(body) <= 8000
        seen += body.split("\n")
    assert seen == rows


# -- compare --------------------------------------------------------------------------------
def test_compare(make):
    store = make().store
    a = store.add_snapshot(
        [{"type": "A", "k": 1, "v": 1}, {"type": "B"}], kind="observed", source="s", type_field="type"
    )
    b = store.add_snapshot(
        [{"type": "A", "k": 1, "v": None}, {"type": "C"}], kind="observed", source="s", type_field="type"
    )
    text = "\n".join(compare(a, b, "", set()))
    assert "B: 1 -> 0" in text and "differs at record 1: B vs C" in text
    assert "  v: 1 -> null" in compare(a, b, "k", set())
    assert "1 matched records are identical" in compare(a, b, "k", {"v"})


def test_compare_empty_list_that_gains_items():
    assert diff({"r": []}, {"r": ["x"]}, set()) == ["  r: [] -> (has items)", "  r.0: (absent) -> x"]


# -- case -----------------------------------------------------------------------------------
def test_quotes_must_be_real(make):
    ctx = make()
    snap = ctx.store.add_snapshot([{"r": '{"status":"FAILED"}'}], kind="observed", source="s")
    case = {"snapshots": []}
    assert case_mod.cite(ctx, case, f"{snap['id']}:0", '"status":"FAILED"')["kind"] == "observed"
    assert case["snapshots"] == [snap["id"]]
    for ref, quote in (
        (f"{snap['id']}:0", "SUCCESS"),
        (f"{snap['id']}:9", "FAILED"),
        (f"{snap['id']}:0", "F"),
    ):
        with pytest.raises(DebugError):
            case_mod.cite(ctx, case, ref, quote)


def test_confirmation_rules():
    ev = {"stance": "for", "kind": "simulated"}
    h = {"evidence": [ev], "checks": [{"outcome": "survived"}]}
    assert "observed" in case_mod.confirm_problems(h)[0]
    h["evidence"] = [ev | {"kind": "observed"}]
    assert case_mod.confirm_problems(h) == []
    assert case_mod.confirm_problems(h | {"checks": []})
    assert case_mod.confirm_problems(h | {"checks": [{"outcome": "survived"}, {"outcome": "disproved"}]})
    h["evidence"].append(ev | {"stance": "against"})
    assert case_mod.confirm_problems(h) and not case_mod.confirm_problems(h | {"note": "why"})


def test_allowed_numbers_show_but_secrets_do_not():
    r = Redactor().allowing(["9055550199", "sk-abcdefghijklmnop1234", "x"])
    data = {"phone": "+19055550199", "t": "shop (905) 555-0199, caller 416-555-0142", "password": "9055550199"}
    out = r.data(data)
    assert out["phone"] == "+19055550199" and "555-0199" in out["t"] and "555-0142" not in out["t"]
    assert out["password"] == "[REDACTED]" and "abcdef" not in r.text("sk-abcdefghijklmnop1234")
    assert "9055550199" not in Redactor().text("call 9055550199")


def test_labels_from_the_script_pass_through():
    data = {
        "phone": "[phone:123456 +1]",
        "password": "[SET]",
        "api_key": "[EMPTY]",
        "note": "password: [SET] a [email:91bc22]",
        "nested": {"token": {"a": "[SET]"}},
    }
    assert Redactor().data(data) == data
    assert Redactor().data({"password": "[SET] hunter2"})["password"] == "[REDACTED]"


def test_emails_are_masked():
    assert Redactor().text("mail jo.doe+x@mail.example.com now") == "mail [EMAIL] now"
    Redactor().text("a" * 200_000 + "@")


def test_script_can_ask_for_input(make):
    with pytest.raises(DebugError, match="(?s)NEEDS INPUT.*which shop"):
        get(make("import sys; print('which shop?', file=sys.stderr); sys.exit(10)"))


def test_script_allow_values(make):
    script = "import json; print(json.dumps({'records': [{'t': '905-555-0199 416-555-0142'}], 'allow_values': %s}))"
    assert get(make(script % "['9055550199']"))[0]["records"] == [{"t": "905-555-0199 ***0142"}]
    with pytest.raises(DebugError, match="must be a list"):
        get(make(script % "'x'"), True)


def test_guide_reaches_claude(tmp_path):
    (tmp_path / "g.md").write_text("Wrong total: look at pricing events.")
    (tmp_path / "c.toml").write_text('project="t"\nguide="g.md"')
    text = build(load(tmp_path / "c.toml")).instructions
    assert "Never run code that takes actions" in text and text.rstrip().endswith("look at pricing events.")


@pytest.mark.parametrize(
    "name, text, message",
    [
        ("../g.md", "x", "inside the project"),
        ("none.md", "x", "inside the project"),
        ("g.md", "x" * 6001, "keep it under"),
        ("g.md", "password: hunter2hunter2", "secret"),
    ],
)
def test_bad_guide(tmp_path, name, text, message):
    root = tmp_path / "project"
    root.mkdir()
    (tmp_path / "g.md").write_text("x")
    (root / "g.md").write_text(text)
    (root / "c.toml").write_text(f'project="t"\nguide="{name}"')
    with pytest.raises(DebugError, match=message):
        load(root / "c.toml")


def test_find_reads_only_the_part_around_the_text(make):
    prompt = "a" * 30_000 + " Pass the NAME exactly " + "b" * 30_000
    call = registered(make(f"import json; print(json.dumps([{{'p': {{'v': {prompt!r}}}, 'n': 5}}]))"))
    ref = re.search(r"snapshot (\w+)", call("debug_fetch", source="s", params={}))[1]
    found = call("debug_get", ref=f"{ref}:0", find="the name exactly")
    assert found.startswith("1 matches") and "Pass the NAME exactly" in found and len(found) < 800
    path, offset = re.search(r"^(\S+)@(\d+):", found, re.M).groups()
    assert path == "p.v" and "NAME" in call("debug_get", ref=f"{ref}:0", path=path, offset=int(offset))[:400]
    assert call("debug_get", ref=f"{ref}:0", path="p", find="NAME exactly").count("p.v@") == 1
    assert call("debug_get", ref=f"{ref}:0", find="absent").startswith("0 matches")
    many = call("debug_get", ref=f"{ref}:0", find="a")
    assert "longer text" in many and len(many) < 8200
    row = call("debug_query", snapshot=ref, text="name EXACTLY")
    assert "match p.v@" in row and "NAME exactly" in row and len(row) < 800
    assert "match" not in call("debug_query", snapshot=ref, text="5", fields=["n"]).split("\n", 1)[1]


def test_hypothesis_id_in_any_case(make):
    call = registered(make())
    case = call("debug_case", action="open", text="symptom").split()[-1]
    call("debug_case", action="hypothesis", case=case, text="theory")
    assert call("debug_case", action="status", case=case, hypothesis="h1", status="rejected") == "H1 is rejected"
