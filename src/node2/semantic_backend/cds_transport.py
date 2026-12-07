"""Bounded, dependency-free JSON framing and client for the selected TCP profile."""

from __future__ import annotations

import asyncio
import json
import math
import struct
import uuid
import time
import sys

VERSION = "star-herd-tcp/v1"
MAX_BODY = 1_048_576


class TransportError(ValueError):
    pass


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise TransportError("Duplicate JSON keys are not permitted.")
        result[key] = value
    return result


def _depth(value, level=0):
    if level > 32:
        raise TransportError("JSON nesting exceeds the supported limit.")
    if isinstance(value, dict):
        for item in value.values():
            _depth(item, level + 1)
    elif isinstance(value, list):
        for item in value:
            _depth(item, level + 1)
    elif isinstance(value, float) and not math.isfinite(value):
        raise TransportError("Non-finite JSON numbers are not permitted.")


def decode(body: bytes) -> dict:
    if not 0 < len(body) <= MAX_BODY:
        raise TransportError("JSON body exceeds the supported limit.")
    try:
        value = json.loads(body.decode("utf-8"), object_pairs_hook=_object,
                           parse_constant=lambda _: (_ for _ in ()).throw(TransportError("Invalid JSON number.")))
        _depth(value)
    except (ValueError, UnicodeError, RecursionError):
        raise TransportError("Invalid or unsupported JSON document.") from None
    if not isinstance(value, dict):
        raise TransportError("JSON body must be an object.")
    return value


def encode(value: dict) -> bytes:
    try:
        _depth(value)
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise TransportError("Response cannot be encoded as bounded JSON.") from None
    if not 0 < len(body) <= MAX_BODY:
        raise TransportError("JSON body exceeds the supported limit.")
    return struct.pack("!I", len(body)) + body


async def read_frame(reader, *, header_timeout=5, body_timeout=10, measurement=None):
    header = await asyncio.wait_for(reader.readexactly(4), header_timeout)
    size = struct.unpack("!I", header)[0]
    if not 0 < size <= MAX_BODY:
        raise TransportError("Unsupported frame length.")
    body = await asyncio.wait_for(reader.readexactly(size), body_timeout)
    if measurement is not None:
        measurement.update(
            utc_ns=time.time_ns(),
            monotonic_ns=time.monotonic_ns(),
            frame_bytes=4 + len(body),
        )
    return decode(body)


def validate_envelope(value: dict, *, auth_mode="token"):
    if auth_mode not in {"token", "vpn"}:
        raise TransportError("Unsupported authentication mode.")
    allowed = {"protocol_version", "operation_id", "operation", "correlation_id",
               "service_token", "payload", "expected_revision"}
    if set(value) - allowed or value.get("protocol_version") != VERSION:
        raise TransportError("Unsupported envelope or protocol version.")
    try:
        operation_id = value["operation_id"]
        if not isinstance(operation_id, str) or str(uuid.UUID(operation_id, version=4)) != operation_id:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError):
        raise TransportError("operation_id must be a canonical UUID4.") from None
    if value.get("operation") not in {"context", "query"} or not isinstance(value.get("payload"), dict):
        raise TransportError("Unsupported operation or payload.")
    if auth_mode == "token":
        token = value.get("service_token")
        if not isinstance(token, str) or not 1 <= len(token) <= 512:
            raise TransportError("A bounded service credential is required.")
    elif "service_token" in value:
        raise TransportError("VPN mode does not accept service tokens.")
    correlation = value.get("correlation_id")
    if correlation is not None and (not isinstance(correlation, str) or not 1 <= len(correlation) <= 128
                                    or any(ord(c) < 32 for c in correlation)):
        raise TransportError("Invalid correlation identifier.")
    if value["operation"] == "context":
        base = value.get("expected_revision")
        if type(base) is not int or not 0 <= base < 2**63:
            raise TransportError("expected_revision must be a nonnegative integer.")
    elif "expected_revision" in value:
        raise TransportError("Queries do not accept expected_revision.")


async def exchange(host: str, port: int, envelope: dict, *, timeout=30, auth_mode="token", timing=None) -> dict:
    """One connection, one exchange, no retries, redirects or ambient proxies."""
    validate_envelope(envelope, auth_mode=auth_mode)
    async with asyncio.timeout(timeout):
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), min(5, timeout))
        try:
            frame = encode(envelope)
            received = {}
            t1 = time.time_ns()
            started_ns = time.monotonic_ns()
            writer.write(frame)
            await asyncio.wait_for(writer.drain(), min(5, timeout))
            try:
                result = await read_frame(
                    reader, header_timeout=timeout,
                    body_timeout=timeout,
                    measurement=received,
                )
            except asyncio.IncompleteReadError:
                raise TransportError("Upstream closed an incomplete response.") from None
            if (result.get("protocol_version") != VERSION or result.get("operation_id") != envelope["operation_id"]
                    or result.get("correlation_id") != envelope.get("correlation_id")
                    or type(result.get("ok")) is not bool or type(result.get("retryable")) is not bool
                    or type(result.get("status_code")) is not int):
                raise TransportError("Invalid or uncorrelated response.")
            status = result["status_code"]
            if not 100 <= status <= 599 or result["ok"] != (200 <= status < 300):
                raise TransportError("Inconsistent response status.")
            if result["ok"] and not isinstance(result.get("result"), dict):
                raise TransportError("Missing response result.")
            if not result["ok"] and not isinstance(result.get("error"), dict):
                raise TransportError("Missing response error.")
            t2 = result.pop("t2", None)
            t3 = result.pop("t3", None)

            if result["ok"]:
                record = _record_timing(
                    envelope, t1, t2, t3,
                    started_ns, received, len(frame),
                )
                if timing is not None and record is not None:
                    timing.update(record)

            return result
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass


def _record_timing(envelope, t1, t2, t3,
                   started_ns, received, request_bytes):
    """Best-effort local measurement; never record payloads."""
    record = None
    try:
        valid = (
            type(t2) is int and type(t3) is int
            and 0 < t2 <= t3 < 2**63
        )

        record = {
            "event": "starherd_transfer_timing",
            "operation_id": envelope["operation_id"],
            "operation": envelope["operation"],
            "t1": t1,
            "t2": t2 if valid else None,
            "t3": t3 if valid else None,
            "t4": received["utc_ns"],
            "request_frame_bytes": request_bytes,
            "response_frame_bytes": received["frame_bytes"],
            "client_interval_ns":
                received["monotonic_ns"] - started_ns,
            "server_timing_available": valid,
        }

        print(
            json.dumps(record, separators=(",", ":")),
            file=sys.stderr,
            flush=True,
        )

    except Exception:
        # Measurement failure must not invalidate delivery.
        pass
    return record
