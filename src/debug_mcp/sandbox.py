"""Run one probe input in an isolated process. Refuses to run if isolation is not available."""

from __future__ import annotations

import functools
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import runner
from .config import Runner
from .errors import DebugError
from .store import cache_root

SANDBOX = "/usr/bin/sandbox-exec"
PRIVATE_DIRS = (
    ".aws", ".ssh", ".config", ".gnupg", ".kube", ".docker", ".azure", ".claude", ".cursor", "Library/Keychains",
)  # fmt: skip
PRIVATE_FILES = (
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".claude.json",
    ".git-credentials",
    ".zsh_history",
    ".bash_history",
)


def _q(path: Path | str) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def profile(work: Path) -> str:
    home = Path.home()
    private = [f"(subpath {_q((home / d).resolve())})" for d in PRIVATE_DIRS]
    private += [f"(literal {_q((home / f).resolve())})" for f in PRIVATE_FILES]
    private.append(f"(subpath {_q(cache_root().resolve())})")
    return "\n".join(
        [
            "(version 1)",
            "(allow default)",
            "(deny network*)",
            "(deny process-fork)",
            '(deny mach-lookup (global-name "com.apple.SecurityServer") (global-name "com.apple.securityd"))',
            "(deny file-write*)",
            f'(allow file-write* (subpath {_q(work)}) (literal "/dev/null"))',
            f'(deny file-read* {" ".join(private)} (regex #"/\\.env(\\.[^/]*)?$"))',
        ]
    )


@functools.lru_cache(maxsize=1)
def unavailable_reason() -> str | None:
    """None when isolation works. Checked by trying it, not by assuming."""
    if sys.platform != "darwin":
        return "probes need macOS sandbox-exec in this version"
    if not Path(SANDBOX).exists():
        return f"{SANDBOX} is missing"
    try:
        ok = runner.run([SANDBOX, "-p", "(version 1)(allow default)", "/usr/bin/true"], Path("/"), 10)
        denied = runner.run([SANDBOX, "-p", "(version 1)(deny default)", "/usr/bin/true"], Path("/"), 10)
    except DebugError as e:
        return str(e)
    if ok.code != 0 or denied.code == 0:
        return "sandbox-exec did not enforce its rules here"
    return None


def run_probe(spec: Runner, root: Path, code: str, data: Any) -> dict:
    """Returns {"status": "ok" | "error" | "blocked" | "timeout" | "crashed", ...}. Not yet redacted."""
    if reason := unavailable_reason():
        raise DebugError(f"probe refused: isolation is unavailable ({reason})")
    if not spec.python.exists():
        raise DebugError(f"runner '{spec.name}': {spec.python} does not exist")
    work = Path(tempfile.mkdtemp(prefix="debug-mcp-")).resolve()
    try:
        (work / "probe_code.py").write_text(code)
        job = {
            "data": data,
            "import_paths": [str(p) for p in spec.import_paths],
            "roots": [str(root), str(work), *(str(p) for p in spec.import_paths)],
            "blocked": spec.blocked,
            "safe": spec.safe,
        }
        (work / "job.json").write_text(json.dumps(job))
        shutil.copy(Path(__file__).with_name("guard.py"), work / "guard.py")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(work),
            "TMPDIR": str(work),
            "LANG": "en_US.UTF-8",
            **spec.env,
        }
        argv = [SANDBOX, "-p", profile(work), str(spec.python), "-I", "-B", str(work / "guard.py")]
        done = runner.run([*argv, str(work / "job.json")], work, spec.timeout_s, env, max_stdout=1024 * 1024)
        output = (done.stdout + b"\n" + done.stderr).decode(errors="replace").strip()[-2000:]
        if done.timed_out:
            result = {"status": "timeout", "message": f"stopped after {spec.timeout_s:g}s"}
        elif done.too_big:
            result = {"status": "crashed", "message": "printed more than 1 MB; stopped"}
        else:
            try:
                result = json.loads((work / "result.json").read_text())
            except (FileNotFoundError, ValueError):
                result = {"status": "crashed", "message": f"no result; exit code {done.code}"}
        if output:
            result["output"] = output
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)
