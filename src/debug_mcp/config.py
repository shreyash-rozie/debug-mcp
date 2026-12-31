"""Load and validate debug-mcp.toml. The config describes sources and runners; it must hold no secrets."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import DebugError
from .redact import Redactor

MAX_GUIDE = 6000
OPTIONAL_COMPONENTS = ("compare", "probe", "case")
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


@dataclass(frozen=True)
class Param:
    name: str
    description: str = ""
    pattern: str | None = None
    enum: tuple[str, ...] | None = None
    default: str | None = None

    def check(self, value: Any) -> str:
        text = str(value)
        if text.startswith("-") or "\0" in text:
            raise DebugError(f"parameter '{self.name}': values may not start with '-' or contain NUL")
        if self.enum is not None and text not in self.enum:
            raise DebugError(f"parameter '{self.name}' must be one of: {', '.join(self.enum)}")
        if self.pattern is not None and not re.fullmatch(self.pattern, text):
            raise DebugError(f"parameter '{self.name}' must match {self.pattern}")
        return text


@dataclass(frozen=True)
class Source:
    name: str
    command: tuple[str, ...]
    description: str = ""
    params: dict[str, Param] = field(default_factory=dict)
    timeout_s: float = 60
    type_field: str | None = None
    time_field: str | None = None

    def resolve(self, given: dict[str, Any]) -> dict[str, str]:
        """Validate parameters. Every declared parameter must be given or have a default."""
        unknown = sorted(set(given) - set(self.params))
        if unknown:
            raise DebugError(f"unknown parameter(s) {unknown}; expected {sorted(self.params)}")
        missing = [n for n, p in self.params.items() if n not in given and p.default is None]
        if missing:
            raise DebugError(f"missing parameter(s): {', '.join(missing)}")
        return {n: p.check(given.get(n, p.default)) for n, p in self.params.items()}

    def argv(self, values: dict[str, str]) -> list[str]:
        # One pass, one argv element each: a value can never add arguments or be re-expanded.
        return [PLACEHOLDER.sub(lambda m: values[m[1]], part) for part in self.command]


@dataclass(frozen=True)
class Runner:
    name: str
    python: Path
    import_paths: tuple[Path, ...]
    env: dict[str, str] = field(default_factory=dict)
    timeout_s: float = 30
    blocked: tuple[str, ...] = ()
    safe: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    path: Path
    project: str
    components: tuple[str, ...]
    sources: dict[str, Source]
    runners: dict[str, Runner]
    redactor: Redactor
    guide: str = ""

    @property
    def root(self) -> Path:
        return self.path.parent


def _only(table: dict, allowed: set[str], where: str) -> None:
    extra = sorted(set(table) - allowed)
    if extra:
        raise DebugError(f"{where}: unknown setting(s) {extra}; allowed: {sorted(allowed)}")


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise DebugError(f"{where} must be a list of strings")
    return tuple(value)


def _timeout(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 600:
        raise DebugError(f"{where}: timeout_s must be between 0 and 600")
    return float(value)


def _param(name: str, raw: dict, where: str) -> Param:
    _only(raw, {"pattern", "enum", "default", "description"}, where)
    if ("pattern" in raw) == ("enum" in raw):
        raise DebugError(f"{where}: set exactly one of pattern or enum")
    if "pattern" in raw:
        try:
            re.compile(raw["pattern"])
        except (re.error, TypeError) as e:
            raise DebugError(f"{where}: bad pattern: {e}") from None
    param = Param(
        name,
        raw.get("description", ""),
        raw.get("pattern"),
        _strings(raw["enum"], f"{where}.enum") if "enum" in raw else None,
        raw.get("default"),
    )
    if param.default is not None:
        param.check(param.default)
    return param


def _source(name: str, raw: dict) -> Source:
    where = f"sources.{name}"
    _only(raw, {"description", "command", "timeout_s", "type_field", "time_field", "params"}, where)
    command = _strings(raw.get("command"), f"{where}.command")
    if not command or PLACEHOLDER.search(command[0]):
        raise DebugError(f"{where}.command must start with a fixed program name")
    params = {n: _param(n, p, f"{where}.params.{n}") for n, p in raw.get("params", {}).items()}
    used = {m for part in command for m in PLACEHOLDER.findall(part)}
    if used != set(params):
        raise DebugError(f"{where}: placeholders {sorted(used)} and params {sorted(params)} must be the same")
    return Source(
        name,
        command,
        raw.get("description", ""),
        params,
        _timeout(raw.get("timeout_s", 60), where),
        raw.get("type_field"),
        raw.get("time_field"),
    )


def _function_patterns(value: Any, where: str) -> tuple[str, ...]:
    patterns = _strings(value, where)
    for p in patterns:
        if "." not in p and "*" not in p:
            raise DebugError(f'{where}: "{p}" can never match; patterns match module.Class.function, so use "*.{p}"')
    return patterns


def _runner(name: str, raw: dict, root: Path) -> Runner:
    where = f"runners.{name}"
    _only(raw, {"python", "import_paths", "env", "timeout_s", "blocked", "safe"}, where)
    if not isinstance(raw.get("python"), str):
        raise DebugError(f"{where}.python is required")
    env = raw.get("env", {})
    if not all(isinstance(v, str) for v in env.values()):
        raise DebugError(f"{where}.env values must be strings")
    return Runner(
        name,
        root / raw["python"],  # not resolved: a virtualenv's python is a symlink and must stay one
        tuple((root / p).resolve() for p in _strings(raw.get("import_paths", ["."]), f"{where}.import_paths")),
        env,
        _timeout(raw.get("timeout_s", 30), where),
        _function_patterns(raw.get("blocked", []), f"{where}.blocked"),
        _function_patterns(raw.get("safe", []), f"{where}.safe"),
    )


def _guide(name: Any, root: Path, redactor: Redactor) -> str:
    """The project's own debugging knowledge, sent to Claude with the server's instructions."""
    file = (root / name).resolve() if isinstance(name, str) else root
    if not file.is_relative_to(root) or not file.is_file():
        raise DebugError(f"guide: must be a file inside the project: {name}")
    text = file.read_text().strip()
    if len(text) > MAX_GUIDE:
        raise DebugError(f"guide: {len(text)} characters; keep it under {MAX_GUIDE}, because Claude reads all of it")
    if redactor.has_secret(text):
        raise DebugError("guide: looks like it contains a secret")
    return text


def load(path: str | Path) -> Config:
    path = Path(path).expanduser().resolve()
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        raise DebugError(f"config not found: {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise DebugError(f"{path.name}: {e}") from None
    _only(raw, {"project", "guide", "components", "sources", "runners", "redact"}, path.name)
    if not isinstance(raw.get("project"), str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", raw["project"]):
        raise DebugError("project is required: letters, digits, '.', '_' and '-' only")

    components = _strings(raw.get("components", []), "components")
    unknown = sorted(set(components) - set(OPTIONAL_COMPONENTS))
    if unknown:
        raise DebugError(f"unknown component(s) {unknown}; available: {list(OPTIONAL_COMPONENTS)}")

    redact = raw.get("redact", {})
    _only(redact, {"patterns", "keys"}, "redact")
    try:
        redactor = Redactor(redact.get("patterns", []), redact.get("keys", []))
    except re.error as e:
        raise DebugError(f"redact.patterns: {e}") from None

    sources = {n: _source(n, s) for n, s in raw.get("sources", {}).items()}
    runners = {n: _runner(n, r, path.parent) for n, r in raw.get("runners", {}).items()}
    literals = [("sources." + s.name, part) for s in sources.values() for part in s.command]
    literals += [("runners." + r.name, v) for r in runners.values() for v in r.env.values()]
    for where, text in literals:
        if redactor.has_secret(text):
            raise DebugError(f"{where}: looks like it contains a secret. Load it inside your script instead")
    if "probe" in components and not runners:
        raise DebugError("the probe component needs at least one [runners.<name>]")
    guide = _guide(raw["guide"], path.parent, redactor) if "guide" in raw else ""
    return Config(path, raw["project"], components, sources, runners, redactor, guide)
