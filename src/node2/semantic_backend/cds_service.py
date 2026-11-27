"""Scoped ingestion/query service for the CDS profile; existing HTTP stays separate."""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .cds import CdsError, CdsStore, digest
from .config import SemanticBackendSettings
from ..answer_templates import TemplateAnswerService
from .ingestion import ContextIngestionService, _fingerprint
from .matching import SemanticMatchingService
from .validation import StarHerdContextValidator, FarmerQueryValidator
from .vector_store import InMemoryVectorStore


@dataclass(frozen=True)
class Principal:
    name: str
    token: str = field(repr=False)
    purpose: str
    mission_ids: tuple[str, ...] = ()
    session_ids: tuple[str, ...] = ()
    source_ids: tuple[str, ...] = ()

    def __post_init__(self):
        if (not isinstance(self.name, str) or not 1 <= len(self.name) <= 128
                or not isinstance(self.token, str) or not 16 <= len(self.token) <= 512
                or self.purpose not in {"context", "query"}
                or not (self.mission_ids or self.session_ids)
                or (self.purpose == "context" and not self.source_ids)):
            raise ValueError("Service identity requires name, private token, purpose and explicit resource scope.")
        for values in (self.mission_ids, self.session_ids, self.source_ids):
            if not isinstance(values, (tuple, list)) or any(not isinstance(v, str) or not 1 <= len(v) <= 128 or v == "*" for v in values):
                raise ValueError("Service scope must contain explicit bounded identifiers.")

    def permits(self, payload):
        context = payload["context"]
        mission, session = context["mission_id"], context["session_id"]
        if mission is not None and mission not in self.mission_ids:
            return False
        if session is not None and session not in self.session_ids:
            return False
        if mission is None and session is None:
            return False
        return self.purpose != "context" or payload["source"]["source_id"] in self.source_ids

    def authorize(self, payload):
        if not self.permits(payload):
            raise CdsError("forbidden", "Requested resource scope is not permitted.", 403)


def load_principals(path):
    try:
        with open(path, encoding="utf-8-sig") as source:
            if len(source.read(65537)) > 65536:
                raise ValueError
            source.seek(0)
            values = json.load(source)
        if not isinstance(values, list) or not 1 <= len(values) <= 16:
            raise ValueError
        principals = [Principal(**item) for item in values]
        if len({p.name for p in principals}) != len(principals) or len({p.token for p in principals}) != len(principals):
            raise ValueError
        return principals
    except (OSError, ValueError, TypeError):
        raise ValueError("Private services file must contain distinct explicitly scoped identities.") from None


class CdsService:
    def __init__(self, store: CdsStore, embedder, principals, *, model_revision, settings=None):
        self.store, self.embedder = store, embedder
        self.principals = tuple(principals)
        if not self.principals or len({p.name for p in principals}) != len(self.principals) or len({p.token for p in principals}) != len(self.principals):
            raise ValueError("Distinct service identities are required.")
        self.settings = settings or SemanticBackendSettings()
        if not isinstance(model_revision, str) or not 1 <= len(model_revision) <= 128:
            raise ValueError("An explicit immutable embedding model revision is required.")
        self.model_revision = model_revision
        self.context_validator, self.query_validator = StarHerdContextValidator(), FarmerQueryValidator()

    def identity(self, payload):
        return digest({"legacy_fingerprint": _fingerprint(payload, self.embedder.model_name,
                                                         self.settings.chunk_max_words, self.settings.chunk_overlap_words),
                       "model_revision": self.model_revision})

    def dispatch(self, envelope):
        principal = None
        supplied = envelope["service_token"].encode("utf-8")
        for candidate in self.principals:
            if hmac.compare_digest(supplied, candidate.token.encode("utf-8")):
                principal = candidate
        if principal is None:
            raise CdsError("unauthorized", "Service authentication is required.", 401)
        if principal.purpose != envelope["operation"]:
            raise CdsError("forbidden", "Service purpose is not permitted.", 403)
        if envelope["operation"] == "context":
            return self.ingest(principal, envelope)
        payload = envelope["payload"]

        if (
            envelope["operation"] == "query"
            and isinstance(payload, dict)
            and payload.get("schema_version") == "starherd-q1q5-query/v1"
        ):
            from .cds_transport import VERSION, encode

            if set(payload) != {"schema_version", "requests", "part"}:
                raise CdsError("invalid_bundle", "Invalid bundle request.", 422)

            part = payload["part"]
            if type(part) is not int or not 1 <= part <= 5:
                raise CdsError("invalid_bundle", "Invalid part number.", 422)

            header = {
                "protocol_version": VERSION,
                "operation_id": envelope["operation_id"],
                "correlation_id": envelope.get("correlation_id"),
                "ok": True,
                "retryable": False,
                "status_code": 200,
            }

            plan = self.plan_query_bundle(
                principal, payload["requests"], header
            )

            if plan["mode"] == "bundle":
                if part != 1:
                    raise CdsError(
                        "invalid_bundle",
                        "Complete bundle has no additional parts.",
                        422,
                    )
                message = plan["messages"][0]
            elif plan["mode"] == "individual":
                message = plan["messages"][part - 1]
            else:
                raise CdsError(
                    "bundle_failed", "Unsupported delivery mode.", 422
                )

            response = {**header, "result": message}

            if len(encode(response)) > 5000:
                raise CdsError(
                    "bundle_too_large",
                    "Response exceeds 5000-byte frame limit.",
                    422,
                )

            return {"status_code": 200, "result": message}

        return self.query(principal, payload)

    def ingest(self, principal, envelope):
        submitted_payload = envelope["payload"]

        # Lightweight Model 3 wire: expand only after arrival at Node 2.
        # Existing CDS context submissions continue through unchanged.
        if "v" in submitted_payload:
            from ..model3_wire_bridge import (
                WireBridgeError,
                convert_model3_wire,
            )
            try:
                submitted_payload = convert_model3_wire(submitted_payload)

                # Bind metadata from the authenticated Node 2 service identity.
                # Never trust client-supplied session/source assignments.
                if len(principal.session_ids) != 1 or len(principal.source_ids) != 1:
                    raise CdsError(
                        "ambiguous_scope",
                        "Lightweight wire requires one approved session and source.",
                        422,
                    )

                submitted_payload["context"]["session_id"] = principal.session_ids[0]
                submitted_payload["source"]["source_id"] = principal.source_ids[0]
            except WireBridgeError as exc:
                raise CdsError("validation_failed", str(exc), 422) from exc

        payload = self.context_validator.validate(submitted_payload)
        principal.authorize(payload)
        expected = envelope["expected_revision"]
        request_hash = digest({"payload": payload, "expected_revision": expected})
        result = self.store.receipt(principal.name, envelope["operation_id"], request_hash, principal.authorize)
        if result is None:
            existing = self.store.current(payload["context_payload_id"], principal.authorize)
            records = []
            if not existing or existing[1] != digest(payload):
                memory = InMemoryVectorStore()
                ContextIngestionService(settings=self.settings, embedder=self.embedder, vector_store=memory).ingest(payload)
                records = memory.list_records()
                dimensions = {len(record.vector) for record in records}
                if len(dimensions) != 1:
                    raise CdsError("invalid_vectors", "Embedding dimensions are inconsistent.")
            result = self.store.ingest(principal=principal.name, operation_id=envelope["operation_id"],
                                       payload=payload, expected_revision=expected, processing_hash=self.identity(payload),
                                       records=records, authorize=principal.authorize, embedding_model=self.embedder.model_name)
        with self.store.transaction() as c:
            revision = c.execute("SELECT current_revision FROM contexts WHERE namespace=%s AND context_id=%s",
                                 (self.store.settings.namespace, payload["context_payload_id"])).fetchone()[0]
        # Existing ingestion result fields stay inside result; revision metadata is transport-only.
        accepted_revision = result["accepted_revision"]
        inner = {key: value for key, value in result.items() if key != "accepted_revision"}
        inner.update(api_version="semantic-retrieval-api/v0.1",
                     received_at=datetime.now(timezone.utc).isoformat())
        return {"status_code": 201 if inner["status"] == "created" else 200, "result": inner,
                "accepted_revision": accepted_revision, "current_revision": revision}

    def plan_query_bundle(self, principal, requests, reply_header):
        """Build Q1-Q5 using one authorized CDS snapshot."""
        from .q1q5_bundle import (
            BundleError,
            build_q1q5_bundle,
            plan_q1q5_delivery,
        )

        expected_questions = (
            ("question_star_herd_isolation_v1", "detect_isolation"),
            ("question_star_herd_lameness_v1", "check_lameness"),
            ("question_star_herd_latest_observation_v1",
             "summarize_latest_observation"),
            ("question_star_herd_mission_summary_v1", "summarize_mission"),
            ("question_star_herd_observations_needing_review_v1",
             "show_observations_needing_review"),
        )

        if not isinstance(requests, list) or len(requests) != 5:
            raise CdsError("invalid_bundle", "Five questions required.", 422)

        validated = []
        selected_scope = None
        selected_id = None
        request_ids = set()

        for index, original_request in enumerate(requests):
            request = self.query_validator.validate(original_request)
            scope = request["scope"]
            question = request["question"]
            refs = scope["context_payload_refs"]

            if (
                (
                    question.get("question_id"),
                    question.get("intent"),
                ) != expected_questions[index]
                or len(refs) != 1
                or not isinstance(refs[0], str)
                or not refs[0]
            ):
                raise CdsError(
                    "invalid_bundle",
                    "Invalid question or selected observation.",
                    422,
                )

            request_id = request["request_id"]
            if request_id in request_ids:
                raise CdsError(
                    "invalid_bundle", "Duplicate request ID.", 422
                )
            request_ids.add(request_id)

            if selected_scope is None:
                selected_scope = scope
                selected_id = refs[0]
            elif scope != selected_scope:
                raise CdsError(
                    "invalid_bundle",
                    "All questions must share one observation scope.",
                    422,
                )

            if (
                scope.get("mission_id") is not None
                and scope["mission_id"] not in principal.mission_ids
            ) or (
                scope.get("session_id") is not None
                and scope["session_id"] not in principal.session_ids
            ):
                raise CdsError(
                    "forbidden", "Requested scope is not permitted.", 403
                )

            validated.append(request)

        # Exactly ONE CDS snapshot for the five questions.
        records, ids = self.store.query_snapshot(
            principal.name,
            validated[0],
            self.identity,
            principal.permits,
            principal.mission_ids,
            principal.session_ids,
        )

        if selected_id not in ids:
            raise CdsError(
                "forbidden", "Selected observation is not permitted.", 403
            )

        # Reuse the existing validated semantic matching infrastructure.
        memory = InMemoryVectorStore()
        memory.records = {
            record.vector_id: record for record in records
        }
        memory.fingerprints = {
            key: "snapshot" for key in ids
        }

        results = []

        for request in validated:
            # Fresh matching service preserves the existing cache isolation.
            result = SemanticMatchingService(
                settings=self.settings,
                embedder=self.embedder,
                vector_store=memory,
            ).query(request)

            result = {
                **result,
                "answer": TemplateAnswerService().build(
                    request, result["matches"]
                ),
            }
            results.append(result)

        try:
            bundle = build_q1q5_bundle(selected_id, results)
            return plan_q1q5_delivery(bundle, reply_header)
        except BundleError as exc:
            raise CdsError(
                "bundle_failed", str(exc), 422
            ) from exc

    def query(self, principal, request):
        request = self.query_validator.validate(request)
        scope = request["scope"]
        if ((scope.get("mission_id") is not None and scope["mission_id"] not in principal.mission_ids)
                or (scope.get("session_id") is not None and scope["session_id"] not in principal.session_ids)):
            raise CdsError("forbidden", "Requested resource scope is not permitted.", 403)
        records, ids = self.store.query_snapshot(principal.name, request, self.identity, principal.permits,
                                                principal.mission_ids, principal.session_ids)
        if set(scope["context_payload_refs"]) - ids:
            raise CdsError("forbidden", "Requested resource scope is not permitted.", 403)
        memory = InMemoryVectorStore()
        memory.records = {record.vector_id: record for record in records}
        memory.fingerprints = {key: "snapshot" for key in ids}
        # A fresh matching service avoids the legacy process-wide result cache.
        result = SemanticMatchingService(settings=self.settings, embedder=self.embedder, vector_store=memory).query(request)
        # Reuse the exact Q1–Q5 answer composer used by the validated 5b HTTP API.
        # Retrieval and evidence remain inside the CDS-scoped snapshot; no local
        # JSON fallback or separate data store is involved.
        result = {**result, "answer": TemplateAnswerService().build(request, result["matches"])}
        return {"status_code": 200, "result": result}
