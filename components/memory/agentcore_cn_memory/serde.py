"""Conversions between the AgentCore wire format (restJson1) and storage."""

from __future__ import annotations

import base64
import json
import secrets
import string
from datetime import datetime, timezone
from typing import Any

from .errors import ValidationException

_ID_ALPHABET = string.ascii_letters + string.digits


def random_suffix(length: int = 10) -> str:
    return "".join(secrets.choice(_ID_ALPHABET) for _ in range(length))


def new_event_id(ts: datetime) -> str:
    """Sortable event id matching the native pattern ``[0-9]+#[a-fA-F0-9]+``: epoch millis + random hex."""
    return f"{int(ts.timestamp() * 1000):013d}#{secrets.token_hex(4)}"


def memory_id_of(value: str) -> str:
    """Data-plane APIs accept either the memory id or its full ARN."""
    return value.rsplit(":memory/", 1)[-1]


def to_epoch(value: datetime | str | float | int | None) -> float | None:
    """Wire timestamps are epoch seconds (botocore restJson1 default)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()


def from_epoch(value: Any, field: str) -> datetime:
    if value is None:
        raise ValidationException(f"{field} is required")
    try:
        if isinstance(value, str):
            try:
                return datetime.fromtimestamp(float(value), tz=timezone.utc)
            except ValueError:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError) as exc:
        raise ValidationException(f"Invalid timestamp for {field}") from exc


def now() -> datetime:
    return datetime.now(timezone.utc)


def encode_token(value: Any) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()


def decode_token(token: str | None) -> Any:
    if not token:
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(token.encode()))
    except ValueError as exc:
        raise ValidationException("Invalid nextToken") from exc


def page_size(value: Any, default: int = 20, maximum: int = 100) -> int:
    size = int(value or default)
    if size < 1 or size > maximum:
        raise ValidationException(f"maxResults must be between 1 and {maximum}")
    return size


def require(body: dict, *names: str) -> None:
    missing = [n for n in names if body.get(n) in (None, "", [])]
    if missing:
        raise ValidationException(f"Missing required parameter(s): {', '.join(missing)}")

