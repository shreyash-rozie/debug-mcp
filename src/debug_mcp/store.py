"""Private on-disk storage for snapshots, probes and cases. Callers redact before saving."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .errors import DebugError

SNAPSHOT_TTL_S = 24 * 3600
PROBE_TTL_S = 7 * 24 * 3600
REF = re.compile(r"(s[0-9a-f]{10}):(\d+)")


def cache_root() -> Path:
    return Path(os.environ.get("DEBUG_MCP_CACHE") or "~/.cache/debug-mcp").expanduser()


class Store:
    def __init__(self, project: str, config_path: Path):
        tag = hashlib.sha256(str(config_path).encode()).hexdigest()[:8]
        self.dir = cache_root() / f"{project}-{tag}"
        self.lock = threading.RLock()
        for path in (cache_root(), self.dir, *(self.dir / k for k in ("snapshots", "probes", "cases"))):
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(0o700)
        self.expire()

    # -- generic documents ------------------------------------------------------------------
    def write(self, kind: str, doc_id: str, doc: dict) -> None:
        folder = self.dir / kind
        fd, tmp = tempfile.mkstemp(dir=folder)  # mkstemp creates the file as 0600
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(doc, f, separators=(",", ":"), ensure_ascii=False)
            os.replace(tmp, folder / f"{doc_id}.json")
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def read(self, kind: str, doc_id: str) -> dict:
        if not re.fullmatch(r"[a-z][0-9a-f]{10}", doc_id):
            raise DebugError(f"'{doc_id}' is not a valid id")
        try:
            return json.loads((self.dir / kind / f"{doc_id}.json").read_text())
        except FileNotFoundError:
            raise DebugError(f"{kind[:-1]} {doc_id} not found; it may have expired") from None

    def all(self, kind: str) -> list[dict]:
        docs = []
        for p in (self.dir / kind).glob("*.json"):
            try:
                docs.append(json.loads(p.read_text()))
            except (FileNotFoundError, ValueError):
                continue
        return sorted(docs, key=lambda d: d["created"])

    # -- snapshots --------------------------------------------------------------------------
    def add_snapshot(self, records: list[dict], **meta: Any) -> dict:
        snap = {"id": new_id("s"), "created": time.time(), **meta, "records": records}
        self.write("snapshots", snap["id"], snap)
        return snap

    def snapshot(self, snap_id: str) -> dict:
        return self.read("snapshots", snap_id)

    def find_cached(self, key: str) -> dict | None:
        """Newest unexpired snapshot for the same source and parameters."""
        for snap in reversed(self.all("snapshots")):
            if snap.get("key") == key and time.time() - snap["created"] < SNAPSHOT_TTL_S:
                return snap
        return None

    def record(self, ref: str) -> tuple[dict, dict]:
        m = REF.fullmatch(ref.strip())
        if not m:
            raise DebugError(f"bad record reference '{ref}'; expected <snapshot id>:<record number>")
        snap = self.snapshot(m[1])
        index = int(m[2])
        if index >= len(snap["records"]):
            raise DebugError(f"{m[1]} has only {len(snap['records'])} records")
        return snap, snap["records"][index]

    def expire(self) -> None:
        with self.lock:
            cited = {s for case in self.all("cases") for s in case.get("snapshots", [])}
            now = time.time()
            for kind, ttl in (("snapshots", SNAPSHOT_TTL_S), ("probes", PROBE_TTL_S)):
                for p in (self.dir / kind).glob("*.json"):
                    try:
                        if p.stem not in cited and now - p.stat().st_mtime > ttl:
                            p.unlink()
                    except FileNotFoundError:
                        continue


def new_id(prefix: str) -> str:
    return prefix + secrets.token_hex(5)
