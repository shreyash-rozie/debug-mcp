"""Run a child process: no shell, no stdin, bounded time and output, whole process group cleaned up."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .errors import DebugError

MAX_STDOUT = 50 * 1024 * 1024
MAX_STDERR = 64 * 1024


@dataclass
class Completed:
    code: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    too_big: bool = False


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run(
    argv: Sequence[str],
    cwd: Path,
    timeout_s: float,
    env: dict[str, str] | None = None,
    max_stdout: int = MAX_STDOUT,
) -> Completed:
    try:
        proc = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,  # stdin is the MCP protocol stream; a child must never read it
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as e:
        raise DebugError(f"could not start {argv[0]}: {e.strerror}") from None

    out, err = bytearray(), bytearray()
    too_big = threading.Event()

    def read_out() -> None:
        while chunk := proc.stdout.read1(65536):
            if len(out) + len(chunk) > max_stdout:
                too_big.set()
                _kill_group(proc)
                return
            out.extend(chunk)

    def read_err() -> None:
        while chunk := proc.stderr.read1(65536):
            err.extend(chunk)
            del err[:-MAX_STDERR]

    readers = [threading.Thread(target=t, daemon=True) for t in (read_out, read_err)]
    for t in readers:
        t.start()
    timed_out = False
    try:
        proc.wait(timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        _kill_group(proc)  # also ends any background children still holding the pipes
        proc.wait()
    for t in readers:
        t.join(5)
    return Completed(proc.returncode, bytes(out), bytes(err), timed_out, too_big.is_set())
