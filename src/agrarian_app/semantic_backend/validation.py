"""STAR-HERD context schema and cross-field validation."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from ..time_range_filter import parse_time_window


SCHEMA_PATH = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "schemas"
    / "star_herd_context_payload.schema.json"
)
QUERY_SCHEMA_PATH = (
    Path(__file__).resolve().parents[3]
    / "docs"
    / "schemas"
    / "farmer_query_request.schema.json"
)
class ContextValidationError(ValueError):
    def __init__(self, details: list[dict[str, str]]) -> None:
        super().__init__("Context payload does not match star-herd-context/v0.1")
        self.details = details


class QueryValidationError(ValueError):
    def __init__(self, details: list[dict[str, str]]) -> None:
        super().__init__("Query request does not match farmer-query-request/v0.1")
        self.details = details
class StarHerdContextValidator:
    def __init__(self, schema_path: Path = SCHEMA_PATH) -> None:
        try:
            from jsonschema import Draft202012Validator, FormatChecker
        except ImportError as error:
            raise RuntimeError("jsonschema is required for context payload validation") from error
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self._validator = Draft202012Validator(schema, format_checker=FormatChecker())

    def validate(self, payload: Any) -> dict[str, Any]:
        errors = sorted(self._validator.iter_errors(payload), key=lambda error: list(error.path))
        details = [
            {
                "path": ".".join(str(part) for part in error.absolute_path) or "$",
                "reason": error.message,
            }
            for error in errors
        ]
        if not details and isinstance(payload, dict):
            details.extend(_cross_field_errors(payload))
        if details:
            raise ContextValidationError(details)
        return payload


class FarmerQueryValidator:
    def __init__(self, schema_path: Path = QUERY_SCHEMA_PATH) -> None:
        try:
            from jsonschema import Draft202012Validator, FormatChecker
        except ImportError as error:
            raise RuntimeError("jsonschema is required for farmer query validation") from error
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self._validator = Draft202012Validator(schema, format_checker=FormatChecker())

    def validate(self, payload: Any) -> dict[str, Any]:
        errors = sorted(self._validator.iter_errors(payload), key=lambda error: list(error.path))
        details = [
            {
                "path": ".".join(str(part) for part in error.absolute_path) or "$",
                "reason": error.message,
            }
            for error in errors
        ]
        if not details:
            try:
                parse_time_window(payload)
            except (ValueError, TypeError) as exc:
                details.append({"path": "extensions.starherd_time_range", "reason": str(exc)})
        if details:
            raise QueryValidationError(details)
        return payload
def _cross_field_errors(payload: dict[str, Any]) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    generated_at = _parse_timestamp(payload["generated_at"])
    observed_at = _parse_timestamp(payload["observed_at"])
    if observed_at > generated_at:
        errors.append({
            "path": "observed_at",
            "reason": "must not be later than generated_at",
        })
    window = payload.get("observation_window")
    if window:
        start_at = _parse_timestamp(window["start_at"])
        end_at = _parse_timestamp(window["end_at"])
        if start_at > end_at:
            errors.append({
                "path": "observation_window.start_at",
                "reason": "must not be later than observation_window.end_at",
            })
        if not start_at <= observed_at <= end_at:
            errors.append({
                "path": "observed_at",
                "reason": "must fall inside observation_window",
            })
    return errors


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
