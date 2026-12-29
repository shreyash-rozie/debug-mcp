import json
import sys

import pytest

from debug_mcp.config import load
from debug_mcp.context import Context
from debug_mcp.store import Store


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG_MCP_CACHE", str(tmp_path / "cache"))
    return tmp_path / "cache"


@pytest.fixture
def make(tmp_path):
    """Build a Context whose source runs the given Python script."""

    def build(script="print('[]')", extra="", timeout=10, components='["compare","probe","case"]'):
        root = tmp_path / "proj"
        root.mkdir(exist_ok=True)
        (root / "src.py").write_text(script)
        (root / "debug-mcp.toml").write_text(f"""
project = "t"
components = {components}
[sources.s]
command = [{json.dumps(sys.executable)}, "src.py", "{{x}}"]
timeout_s = {timeout}
type_field = "type"
time_field = "at"
[sources.s.params]
x = {{ pattern = ".*", default = "1" }}
[runners.r]
python = {json.dumps(sys.executable)}
import_paths = ["."]
timeout_s = 10
{extra}
""")
        config = load(root / "debug-mcp.toml")
        return Context(config, Store(config.project, config.path))

    return build
