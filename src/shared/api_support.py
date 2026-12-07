"""Shared HTTP response helpers for the STAR-HERD application."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any


API_VERSION = "semantic-retrieval-api/v0.1"


class SemanticRetrievalError(Exception):
    """HTTP-friendly semantic service error."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def error_payload(
    error: SemanticRetrievalError, correlation_id: str | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "api_version": API_VERSION,
        "error": {"code": error.code, "message": error.message},
        "correlation_id": correlation_id
        or f"corr_semantic_{hashlib.sha256(utc_now().encode()).hexdigest()[:12]}",
    }
    if error.details:
        payload["error"]["details"] = error.details
    return payload
