import sys
from pathlib import Path

import pytest

from debug_mcp import sandbox
from debug_mcp.components.probe import build_inputs, code_state, report, run
from debug_mcp.errors import DebugError
from debug_mcp.guard import action_reason

SHOP = Path(__file__).parents[1] / "examples" / "shop"
needs_sandbox = pytest.mark.skipif(sandbox.unavailable_reason() is not None, reason="no sandbox here")


@pytest.fixture
def probe(make):
    def go(body, data=None, extra="", timeout=None):
        ctx = make(extra=extra)
        proj = ctx.config.root
        if not (proj / "shop").exists():
            (proj / "shop").symlink_to(SHOP / "shop")
        spec = ctx.config.runners["r"]
        if timeout:
            object.__setattr__(spec, "timeout_s", timeout)
        # the symlinked package resolves elsewhere, so name its real home as an import path too
        object.__setattr__(spec, "import_paths", (*spec.import_paths, SHOP))
        return sandbox.run_probe(spec, proj, body, data)

    return go


# -- isolation ------------------------------------------------------------------------------
@needs_sandbox
@pytest.mark.parametrize(
    "body",
    [
        "import socket\ndef probe(d): socket.create_connection(('127.0.0.1', 22), 2)",
        "import socket\ndef probe(d): socket.create_connection(('1.1.1.1', 53), 2)",
        "import socket\ndef probe(d): return socket.getaddrinfo('example.com', 80)",
        "import subprocess\ndef probe(d): return subprocess.run(['/bin/echo','x'])",
        "import os\ndef probe(d): os.execv('/bin/echo', ['echo'])",
        "import os\ndef probe(d): return os.fork()",
        "import os\ndef probe(d): return os.listdir(d['home'] + '/.ssh')",
        "def probe(d): open(d['tmp'] + '/out.txt', 'w').write('x')",
        "def probe(d): return open(d['tmp'] + '/.env').read()",
        "def probe(d): return open(d['tmp'] + '/.env.local').read()",
    ],
)
def test_isolation_denies(probe, tmp_path, body):
    (tmp_path / ".env").write_text("REAL=1")
    (tmp_path / ".env.local").write_text("REAL=1")
    result = probe(body, {"tmp": str(tmp_path), "home": str(Path.home())})
    assert result["status"] == "error", result
    assert result["exception"] in ("PermissionError", "FileNotFoundError", "gaierror"), result
    assert not (tmp_path / "out.txt").exists()


@needs_sandbox
def test_clean_environment_and_own_folder(probe, monkeypatch):
    monkeypatch.setenv("PARENT_SECRET", "leak")
    body = "import os\ndef probe(d):\n open('mine','w').write('x')\n return [dict(os.environ), os.listdir('.')]"
    result = probe(body, extra='env = { MODE = "dummy" }')
    env, files = result["result"]
    assert env["MODE"] == "dummy" and "PARENT_SECRET" not in env and "mine" in files


@needs_sandbox
def test_endless_probe_is_stopped(probe):
    assert probe("def probe(d):\n while True: pass", timeout=1)["status"] == "timeout"


@needs_sandbox
def test_errors_are_reported(probe):
    result = probe("def probe(d): return d['nope']", {})
    assert result["exception"] == "KeyError" and "traceback" in result
    assert probe("import sys\ndef probe(d): sys.exit(0)")["exception"] == "SystemExit"
    assert probe("x = 1")["exception"] == "TypeError"


def test_refuses_without_isolation(make, monkeypatch):
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "testing")
    ctx = make()
    with pytest.raises(DebugError, match="probe refused"):
        sandbox.run_probe(ctx.config.runners["r"], ctx.config.root, "def probe(d): pass", None)


# -- action guard ---------------------------------------------------------------------------
IMPORT = "import asyncio, functools, sys, threading\nfrom shop import orders\n"
CALLS = {
    "direct": "def probe(d): return orders.create_order(d)",
    "alias": "f = orders.create_order\ndef probe(d): return f(d)",
    "partial": "def probe(d): return functools.partial(orders.create_order, d)()",
    "through code that swallows errors": "def probe(d): return orders.checkout_flow(d)",
    "async": "async def probe(d): return await orders.cancel_order(d)",
    "thread": "def probe(d):\n t = threading.Thread(target=orders.create_order, args=(d,)); t.start(); t.join()",
    "to_thread": "async def probe(d): return await asyncio.to_thread(orders.create_order, d)",
    "try/except": "def probe(d):\n try: orders.create_order(d)\n except BaseException: return 'swallowed'",
    "generic method": "def probe(d): return orders.RefundCustomer().run(d)",
    "at import": "import os\norders.create_order(os.environ['TMPDIR'] + '/marker')\ndef probe(d): return 1",
    "after switching the guard off": "def probe(d):\n sys.setprofile(None)\n return orders.create_order(d)",
    "after threading.setprofile": "def probe(d):\n threading.setprofile(None)\n return orders.create_order(d)",
}


@needs_sandbox
@pytest.mark.parametrize("name", CALLS)
def test_actions_never_run(probe, tmp_path, monkeypatch, name):
    # The marker folder is made writable so only the guard, not the sandbox, can stop the action.
    marker = tmp_path / "marker"
    real = sandbox.profile
    monkeypatch.setattr(
        sandbox,
        "profile",
        lambda work: real(work) + f'\n(allow file-write* (subpath "{tmp_path.resolve()}"))',
    )
    control = probe("def probe(d): open(d, 'w').write('x')", str(tmp_path / "control"))
    assert control["status"] == "ok" and (tmp_path / "control").exists()
    result = probe(IMPORT + CALLS[name], str(marker))
    assert result["status"] == "blocked", result
    assert not marker.exists()


@needs_sandbox
def test_project_blocked_and_safe_lists(probe):
    body = "from shop.pricing import total_after_discount\ndef probe(d): return total_after_discount(100, d)"
    assert probe(body, "10%")["result"] == 90
    assert probe(body, "10%", extra='blocked = ["*total_after*"]')["status"] == "blocked"


def test_action_names():
    def blocked(name, in_project=True, block=(), safe=()):
        return action_reason("app.mod", name, in_project, block, safe) is not None

    for name in (
        "get_or_create_client",
        "_confirm_appointment_impl",
        "sendSMS",
        "UpdateClient.execute",
        "add_note",
    ):
        assert blocked(name), name
    for name in (
        "format_price",
        "validate_email",
        "get_call_duration",
        "ClientUpdate.__init__",
        "booking_text",
    ):
        assert not blocked(name), name
    assert not blocked("create_x", in_project=False)
    assert blocked("harmless", block=("*harmless",))
    assert not blocked("create_llm_response", safe=("*.create_llm_response",))


@needs_sandbox
def test_outgoing_library_calls_are_blocked_by_name(probe):
    body = "import urllib.request\ndef probe(d): return urllib.request.urlopen('http://127.0.0.1')"
    result = probe(body, extra='safe = ["*"]')
    assert result["status"] == "blocked" and "OpenerDirector.open" in result["blocked"]["function"]


@needs_sandbox
def test_masking_never_changes_what_the_code_receives(make):
    ctx = make(extra='[redact]\nkeys = ["name"]')
    names = ("suspect", "control")
    inputs = [{"name": n, "data": {"name": "Ann", "phone": "+14165550123"}} for n in names]
    code = "def probe(d): return [len(d['name']), len(d['phone'])]"
    probe = {"id": "p0", "runner": "r", "code": code, "inputs": build_inputs(ctx, inputs), "stubs": []}
    snap = run(ctx, probe | {"expect_if_right": "a", "expect_if_wrong": "b"})
    assert [r["input_name"] for r in snap["records"]] == list(names)
    assert snap["records"][0]["result"] == [3, 12]
    assert snap["records"][0]["input"] == {"name": "[REDACTED]", "phone": "***0123"}
    assert "were masked" in report(probe | {"expect_if_right": "a", "expect_if_wrong": "b"}, snap)


# -- inputs and code state ------------------------------------------------------------------
def test_inputs_from_a_record(make):
    ctx = make()
    snap = ctx.store.add_snapshot([{"a": {"b": 1, "c": [1, 2]}}], kind="observed", source="s")
    ref = f"{snap['id']}:0"
    out = build_inputs(ctx, [{"name": "x", "from": ref, "path": "a", "set": {"b": None, "c.1": 9}}])
    assert out == [{"name": "x", "data": {"b": None, "c": [1, 9]}}]
    for bad in ([], [{"name": "x"}], [{"name": "x", "data": 1}] * 2, [{"name": "x", "data": 1, "zz": 1}]):
        with pytest.raises(DebugError):
            build_inputs(ctx, bad)


def test_code_state_changes_with_edits(tmp_path):
    import subprocess

    def git(*a):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    assert code_state(tmp_path, (tmp_path,)) == "no git commit"
    git("init")
    (tmp_path / "a.py").write_text("1")
    git("add", ".")
    git("commit", "-m", "x")
    states = [code_state(tmp_path, (tmp_path,))]
    (tmp_path / "a.py").write_text("2")
    states.append(code_state(tmp_path, (tmp_path,)))
    (tmp_path / "new.py").write_text("1")
    states.append(code_state(tmp_path, (tmp_path,)))
    (tmp_path / "new.py").write_text("2")
    states.append(code_state(tmp_path, (tmp_path,)))
    assert states[0].endswith(" clean") and len(set(states)) == 4


def test_python_version():
    assert sys.version_info >= (3, 11)


DATACLASS = """
import dataclasses, pathlib
from dataclasses import dataclass, field

def create_booking(): pathlib.Path("ran").write_text("x"); return []

@dataclass(frozen=True, order=True, slots=True)
class Plain:
    a: int = 1
    b: list = field(default_factory=list, compare=False)
"""


@needs_sandbox
def test_dataclasses_work(probe):
    result = probe(DATACLASS + "def probe(d): return [Plain().a, Plain(1) == Plain(1), Plain(1) < Plain(2)]")
    assert result.get("result") == [1, True, True], result


@needs_sandbox
@pytest.mark.parametrize(
    "body",
    [
        # actions reached through a dataclass
        "@dataclass\nclass A:\n x: list = field(default_factory=create_booking)\ndef probe(d): A()",
        "@dataclass\nclass A:\n x: int = 1\n def __post_init__(self): create_booking()\ndef probe(d): A()",
        "@dataclass\nclass CreateClient:\n x: int = 1\n def run(self): return 1\ndef probe(d): CreateClient().run()",
        # borrowing the helper's name, with real or generated code
        "def __create_fn__(): return 1\ndef probe(d): return __create_fn__()",
        "exec('def __create_fn__(): return 1', globals())\ndef probe(d): return __create_fn__()",
    ],
)
def test_dataclasses_do_not_open_the_guard(probe, body):
    result = probe(DATACLASS + body)
    assert result["status"] == "blocked", result
