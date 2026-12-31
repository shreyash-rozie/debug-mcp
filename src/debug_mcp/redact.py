"""Remove secrets and phone numbers. Runs before anything is stored or returned."""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Iterable
from typing import Any

MASK = "[REDACTED]"
RULES_VERSION = 2  # raise when the built-in masking changes, so old snapshots are not reused
# Labels a script's own masking may use. They hold no data, so they pass through.
_LABEL = re.compile(r"\[(?:SET|EMPTY|hidden(?:: [a-z ]{1,40})?|(?:phone|email):[0-9a-f]{4,16}(?: \+?[a-z0-9]{1,5})?)\]")
_SECRET_WORDS = (
    r"password|passwd|passphrase|secret|secrets|token|api_?key|access_?key|private_?key|auth_?key"
    r"|authorization|cookie|credential|credentials"
)
# "InputTokens" (plural) is a count and "TokenType" is not a secret: match a whole final word only.
_SECRET_KEY = re.compile(rf"(?:^|_)(?:{_SECRET_WORDS})$")
_PHONE_KEY = re.compile(r"(?:^|_)(?:phone|mobile|msisdn|phone_number|mobile_number|to_number|from_number)$")
_SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), MASK),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]+){0,4}"), MASK),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"), rf"\1 {MASK}"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), MASK),
    (re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{16,}"), MASK),
    (re.compile(r"\b(?:gh[pousr]_|github_pat_|xox[abeprs]-|AIza|SG\.)[A-Za-z0-9_.-]{16,}"), MASK),
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]+:)[^\s/@]+@", re.I), rf"\1{MASK}@"),
    # key=value or "key": "value" inside free text and JSON-encoded strings
    (
        re.compile(
            r"""(?i)((?<![a-z])(?:[a-z0-9]+[_-])*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key"""
            r"""|private[_-]?key|authorization)\\*["']?\s*[:=]\s*\\*["']?)(?!\[REDACTED\]|\[SET\]|\[EMPTY\]|\[hidden|null\b|bearer\b|basic\b)"""
            r"""[^\s"'\\,;&}\]]{4,}"""
        ),
        rf"\1{MASK}",
    ),
]
_PHONES = re.compile(
    r"(?<![\w.+-])(?:\+\d[\d ().-]{8,17}\d"  # international
    r"|(?:1[-. ]?)?\(?[2-9]\d{2}\)?[-. ]?[2-9]\d{2}[-. ]?\d{4})(?![\w-]|\.\d)"  # North American
)


_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]{1,64}(?:@|%40)[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,5}\.[A-Za-z]{2,24}")


def _number(text: str) -> str:
    digits = re.sub(r"\D", "", text)
    return digits[1:] if len(digits) == 11 and digits[0] == "1" else digits


def _snake(key: str) -> str:
    key = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", key)
    return re.sub(r"[^A-Za-z0-9]+", "_", key).strip("_").lower()


def _mask_phone(text: str) -> str:
    digits = re.sub(r"\D", "", text)
    return f"***{digits[-4:]}" if len(digits) >= 8 else MASK


class Redactor:
    allowed: frozenset[str] = frozenset()

    def __init__(self, patterns: Iterable[str] = (), keys: Iterable[str] = ()):
        patterns = list(patterns)
        self._extra = [re.compile(p) for p in patterns]
        self._keys = {_snake(k) for k in keys}
        # Part of the snapshot cache key, so changing the masking never returns data saved under old rules.
        self.rules = [RULES_VERSION, patterns, sorted(self._keys)]
        # Exact values of this process's own secret-looking variables, in case a script echoes one.
        values = {v for k, v in os.environ.items() if len(v) >= 8 and _SECRET_KEY.search(_snake(k))}
        self._env_values = sorted(values, key=len, reverse=True)

    def allowing(self, numbers: Iterable[Any]) -> Redactor:
        """A copy that shows these phone numbers, such as a business's own. Everything else stays masked."""
        other = copy.copy(self)
        other.allowed = frozenset(n for v in numbers if 7 <= len(n := _number(str(v))) <= 15)
        return other

    def _phone(self, text: str) -> str:
        return text if _number(text) in self.allowed else _mask_phone(text)

    def has_secret(self, text: str) -> bool:
        return self._secrets(text) != text

    def _secrets(self, text: str) -> str:
        for value in self._env_values:
            text = text.replace(value, MASK)
        for pattern, replacement in _SECRET_PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    def text(self, text: str) -> str:
        text = self._secrets(text)
        for pattern in self._extra:
            text = pattern.sub(MASK, text)
        text = _EMAIL.sub("[EMAIL]", text)
        return _PHONES.sub(lambda m: self._phone(m[0]), text)

    def data(self, value: Any, key: str = "") -> Any:
        name = _snake(key) if key else ""
        if name and (name in self._keys or _SECRET_KEY.search(name)):
            return self._mask_all(value)
        if isinstance(value, dict):
            return {self.text(str(k)): self.data(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.data(v, key) for v in value]
        if name and _PHONE_KEY.search(name) and isinstance(value, (str, int)) and not isinstance(value, bool):
            if (
                _LABEL.fullmatch(str(value))
                or not re.search(r"\d{4}", str(value))
                or self._phone(str(value)) == str(value)
            ):
                return value
            return _mask_phone(str(value))
        return self.text(value) if isinstance(value, str) else value

    def _mask_all(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: self._mask_all(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._mask_all(v) for v in value]
        return (
            value if value is None or value == "" or isinstance(value, bool) or _LABEL.fullmatch(str(value)) else MASK
        )
