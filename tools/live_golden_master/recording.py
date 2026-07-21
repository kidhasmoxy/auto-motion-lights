"""Timestamped, redacted evidence recording."""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_SECRET_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "password",
    "refresh_token",
    "set-cookie",
    "token",
}
_BEARER = re.compile(r"(?i)bearer\s+[a-z0-9._~+/=-]+")
_URL_IN_TEXT = re.compile(r"(?:https?|wss?)://[^\s'\"<>]+")


def utc_now() -> str:
    """Return an RFC 3339 UTC timestamp."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _is_secret_key(value: object) -> bool:
    key = str(value).lower().replace("-", "_")
    if key.endswith("_file"):
        return False
    return key in {item.replace("-", "_") for item in _SECRET_KEYS} or any(
        fragment in key
        for fragment in (
            "access_token",
            "api_key",
            "auth_token",
            "authorization",
            "cookie",
            "credential",
            "password",
            "refresh_token",
            "secret",
        )
    )


def redact_url(value: str) -> str:
    """Redact common credential-bearing query parameters."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return _BEARER.sub("Bearer <redacted>", value)
    if not parts.scheme or not parts.netloc:
        return _BEARER.sub("Bearer <redacted>", value)
    query = [
        (key, "<redacted>" if _is_secret_key(key) else item)
        for key, item in parse_qsl(parts.query, keep_blank_values=True)
    ]
    clean = urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )
    return _BEARER.sub("Bearer <redacted>", clean)


def redact(value: Any, *, key: object | None = None) -> Any:
    """Recursively remove credentials from evidence-bound values."""
    if key is not None and _is_secret_key(key):
        return "<redacted>"
    if isinstance(value, dict):
        return {str(item): redact(nested, key=item) for item, nested in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        if value.startswith(("http://", "https://", "ws://", "wss://")):
            return redact_url(value)
        without_bearer = _BEARER.sub("Bearer <redacted>", value)
        return _URL_IN_TEXT.sub(lambda match: redact_url(match.group()), without_bearer)
    return value


class EvidenceRecorder:
    """Append-only per-case evidence recorder with two clocks."""

    def __init__(self, case_id: str, path: Path) -> None:
        self.case_id = case_id
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._started_ns = time.monotonic_ns()
        self._sequence = 0
        self._secrets: set[str] = set()
        self.records: list[dict[str, Any]] = []

    @property
    def elapsed_ms(self) -> float:
        return (time.monotonic_ns() - self._started_ns) / 1_000_000

    def register_secret(self, value: str) -> None:
        """Register a loaded secret for exact replacement in all later evidence."""
        if value:
            self._secrets.add(value)

    def sanitize(self, value: Any) -> Any:
        """Redact structural secrets plus every credential loaded during this run."""
        value = redact(value)
        if isinstance(value, dict):
            return {key: self.sanitize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.sanitize(item) for item in value]
        if isinstance(value, str):
            for secret in self._secrets:
                value = value.replace(secret, "<redacted>")
        return value

    def record(
        self,
        kind: str,
        *,
        system: str | None = None,
        phase: str | None = None,
        action_id: str | None = None,
        payload: Any = None,
    ) -> dict[str, Any]:
        """Record and immediately flush a JSONL evidence item."""
        self._sequence += 1
        item = {
            "sequence": self._sequence,
            "case_id": self.case_id,
            "kind": kind,
            "system": system,
            "phase": phase,
            "action_id": action_id,
            "at_utc": utc_now(),
            "monotonic_ns": time.monotonic_ns(),
            "relative_ms": round(self.elapsed_ms, 3),
            "payload": self.sanitize(payload),
        }
        encoded = json.dumps(item, sort_keys=True, separators=(",", ":"))
        self.records.append(item)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.write("\n")
            stream.flush()
        return item
