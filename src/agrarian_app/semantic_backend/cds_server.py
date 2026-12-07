"""Bounded asyncio TCP listener; all database work stays in bounded worker threads."""

from __future__ import annotations

import asyncio
import copy
import time
import struct

from .cds import CdsError
from .cds_transport import VERSION, TransportError, encode, read_frame, validate_envelope
from .validation import ContextValidationError, QueryValidationError



COMPACT_QUERY_VERSION = "starherd-compact-query/v0.1"
REDUCED_RESPONSE_VERSION = "starherd-reduced-response/v0.1"
COMPACT_FRAME_LIMIT = 5000

QUESTION_INTENTS = {
    "question_star_herd_isolation_v1": "detect_isolation",
    "question_star_herd_lameness_v1": "check_lameness",
    "question_star_herd_latest_observation_v1":
        "summarize_latest_observation",
    "question_star_herd_mission_summary_v1":
        "summarize_mission",
    "question_star_herd_observations_needing_review_v1":
        "show_observations_needing_review",
}


def _selected_model3_query(request):
    if not isinstance(request, dict):
        return False

    question = request.get("question")
    scope = request.get("scope")

    if not isinstance(question, dict) or not isinstance(scope, dict):
        return False

    qid = question.get("question_id")
    refs = scope.get("context_payload_refs")

    return (
        request.get("schema_version") == "farmer-query-request/v0.1"
        and isinstance(qid, str)
        and qid in QUESTION_INTENTS
        and question.get("intent") == QUESTION_INTENTS[qid]
        and isinstance(refs, list)
        and len(refs) == 1
        and isinstance(refs[0], str)
        and refs[0].startswith("ctx_model3_")
    )


def _reduce_additional_details(compact, request):
    """Remove only the repeated rendering of Step 7 in selected Q4.

    Preserve original structured observations and all other fields.
    Unknown or nonstandard answer layouts are not modified.
    """
    from ..compact_response import COMPACT_VERSION
    from ..answer_templates import farmer_step_text

    if not _selected_model3_query(request):
        return None

    if request["question"]["intent"] != "summarize_mission":
        return None

    if compact.get("schema_version") != COMPACT_VERSION:
        return None

    if compact.get("status") != "matches_found":
        return None

    records = compact.get("records", [])

    if len(records) != 1:
        return None

    answer = compact.get("answer", {})

    if answer.get("mode") != "service_generated":
        return None

    text = answer.get("text")

    if not isinstance(text, str):
        return None

    steps = {
        row[0]: row[1]
        for row in records[0]["steps"]
    }

    rendered = {
        n: farmer_step_text(n, steps[n]).strip()
        for n in (4, 5, 7, 8)
        if n in steps and steps[n]
    }

    optional = rendered.get(7)

    if not optional:
        return None

    mandatory = [
        rendered[n]
        for n in (4, 5, 8)
        if rendered.get(n)
    ]

    # Do not suppress a duplicated qualification.
    if not mandatory or optional in mandatory:
        return None

    complete = " ".join(dict.fromkeys(
        rendered[n]
        for n in (4, 5, 7, 8)
        if rendered.get(n)
    ))

    retained = " ".join(dict.fromkeys(mandatory))

    # Use the exact existing answer-composer boundary.
    # No arbitrary sentence splitting or semantic rewriting.
    label = "Additional details: "

    if text.count(label) != 1:
        return None

    start = text.index(label) + len(label)

    # Locate the existing answer-composer boundaries
    # using literal labels instead of regular expressions.
    positions = [
        position
        for marker in (
            " UAV camera location:",
            " Image capture time (",
            " Image capture time:",
        )
        if (position := text.find(marker, start)) != -1
    ]

    end = min(positions, default=len(text))

    if text[start:end] != complete:
        return None

    reduced = copy.deepcopy(compact)

    reduced["schema_version"] = REDUCED_RESPONSE_VERSION

    reduced["answer"]["text"] = (
        text[:start] + retained + text[end:]
    )

    return reduced


def _compact_size_error(response):
    return {
        "protocol_version": VERSION,
        "operation_id": response.get("operation_id"),
        "correlation_id": response.get("correlation_id"),
        "ok": False,
        "status_code": 422,
        "retryable": False,
        "error": {
            "code": "compact_response_too_large",
            "message": "Essential response exceeds communication limit.",
        },
        "r": 2,
    }


def _compact_profile_frame(response, envelope, received):
    """Check the complete transmitted frame, including timestamps."""

    try:
        frame = _append_timestamps(
            encode(response), response, envelope, received
        )

        if len(frame) <= COMPACT_FRAME_LIMIT:
            return frame

        if response.get("ok") is True:
            reduced = _reduce_additional_details(
                response["result"],
                envelope["payload"]["request"],
            )

            if reduced is not None:
                candidate = {
                    **response,
                    "result": reduced,
                    "r": 1,
                }

                frame = _append_timestamps(
                    encode(candidate),
                    candidate,
                    envelope,
                    received,
                )

                if len(frame) <= COMPACT_FRAME_LIMIT:
                    return frame

    except TransportError:
        pass

    return encode(_compact_size_error(response))


class CdsTcpServer:
    def __init__(self, service, *, max_connections=16):
        self.service = service
        self.max_connections = max_connections
        self.active = 0
        self.ingestion = asyncio.Lock()
        self.tasks = set()
        self.server = None

    async def start(self, host="127.0.0.1", port=0):
        self.server = await asyncio.start_server(self.handle, host, port, limit=1_048_580)
        return self.server.sockets[0].getsockname()[1]

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        # Commit work is reconciled rather than abandoned on clean shutdown.
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)

    async def work(self, envelope, peer_ip=None):
        # Cancellation must not release admission/ingestion capacity while a DB
        # commit continues in a thread. A lost reply is reconciled by its receipt.
        if self.service.auth_mode == "vpn":
            operation = asyncio.to_thread(
                self.service.dispatch, envelope, peer_ip=peer_ip
            )
        else:
            operation = asyncio.to_thread(
                self.service.dispatch, envelope
            )
        worker = asyncio.create_task(operation)
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            try:
                await worker
            except Exception:
                pass
            raise

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        envelope = {}
        received = {}
        compact_requested = False
        admitted = self.active < self.max_connections
        if admitted:
            self.active += 1
        response = {"protocol_version": VERSION, "operation_id": None, "correlation_id": None}
        try:
            if not admitted:
                # No body allocation for rejected excess connections.
                return
            async with asyncio.timeout(30):
                envelope = await read_frame(reader, measurement=received)
                validate_envelope(
                    envelope, auth_mode=self.service.auth_mode
                )
                peer = writer.get_extra_info("peername")
                peer_ip = peer[0] if isinstance(peer, tuple) and peer else None
                response.update(operation_id=envelope["operation_id"], correlation_id=envelope.get("correlation_id"))
                payload = envelope["payload"]
                compact_requested = (
                    envelope["operation"] == "query"
                    and payload.get("schema_version") == COMPACT_QUERY_VERSION
                )

                work_envelope = envelope

                if compact_requested:
                    if received["frame_bytes"] > COMPACT_FRAME_LIMIT:
                        raise CdsError(
                            "compact_request_too_large",
                            "Compact query exceeds communication limit.",
                            422,
                        )

                    if (
                        set(payload) != {"schema_version", "request"}
                        or not _selected_model3_query(payload.get("request"))
                    ):
                        raise CdsError(
                            "invalid_compact_query",
                            "Invalid selected Model 3 query.",
                            422,
                        )

                    work_envelope = {
                        **envelope,
                        "payload": payload["request"],
                    }

                if envelope["operation"] == "context":
                    async with self.ingestion:
                        result = await self.work(work_envelope, peer_ip)
                else:
                    result = await self.work(work_envelope, peer_ip)

                if compact_requested:
                    from ..compact_response import (
                        CompactResponseError, encode_compact,
                    )

                    semantic = result["result"]

                    # Existing no-match answers can use template mode.
                    # Retain their original representation under the cap.
                    if semantic.get("status") != "no_matches":
                        try:
                            result = {
                                **result,
                                "result": encode_compact(
                                    semantic,
                                    work_envelope["payload"],
                                ),
                            }
                        except CompactResponseError:
                            raise CdsError(
                                "compact_response_unsupported",
                                "Response cannot be represented losslessly.",
                                422,
                            ) from None

                    response["r"] = 0

                response.update(ok=True, retryable=False, **result)
        except CdsError as error:
            response.update(ok=False, status_code=error.status, retryable=error.status in {429, 503},
                            error={"code": error.code, "message": str(error)})
        except (ContextValidationError, QueryValidationError):
            response.update(ok=False, status_code=422, retryable=False,
                            error={"code": "validation_failed", "message": "Payload does not satisfy the application contract."})
        except (TransportError, asyncio.IncompleteReadError):
            response.update(ok=False, status_code=400, retryable=False,
                            error={"code": "invalid_envelope", "message": "Invalid or unsupported TCP message."})
        except TimeoutError:
            response.update(ok=False, status_code=503, retryable=True,
                            error={"code": "service_timeout", "message": "Service exchange timed out; retry the same operation."})
        except Exception:
            response.update(ok=False, status_code=503, retryable=True,
                            error={"code": "service_unavailable", "message": "Service is unavailable."})
        finally:
            try:
                if admitted:
                    if compact_requested:
                        frame = _compact_profile_frame(
                            response, envelope, received
                        )
                    else:
                        try:
                            frame = encode(response)
                        except TransportError:
                            response = {**response, "ok": False, "status_code": 503, "retryable": True,
                                        "error": {"code": "response_too_large", "message": "Response exceeds service capacity."}}
                            response.pop("result", None)
                            frame = encode(response)
                        frame = _append_timestamps(
                            frame, response, envelope, received
                        )
                    writer.write(frame)
                    await asyncio.wait_for(writer.drain(), 5)
            except (OSError, TimeoutError):
                pass
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 5)
            except (OSError, TimeoutError):
                pass
            if admitted:
                self.active -= 1
            self.tasks.discard(task)


def _append_timestamps(frame, response, envelope, received):
    """Return two timestamps without changing semantic results."""
    if response.get("ok") is not True or not received:
        return frame

    try:
        if "t2" in response or "t3" in response:
            return frame

        t2 = received["utc_ns"]

        # T3 is captured after ordinary response encoding.
        t3 = time.time_ns()

        if not 0 < t2 <= t3 < 2**63:
            return frame

        suffix = (
            ',"t2":' + str(t2) + ',"t3":' + str(t3) + '}'
        ).encode("ascii")

        body = frame[4:-1] + suffix

        # Preserve the existing protocol capacity.
        if len(body) > 1_048_576:
            return frame

        # Preserve the existing lightweight bundle limit.
        if (
            envelope["payload"].get("schema_version")
            == "starherd-q1q5-query/v1"
            and len(body) + 4 > 5000
        ):
            return frame

        return struct.pack("!I", len(body)) + body

    except Exception:
        # Deliver the original response if timings cannot fit.
        return frame
