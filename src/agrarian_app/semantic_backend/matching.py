"""Semantic context retrieval, kept separate from farmer-answer generation."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .config import SemanticBackendSettings
from .embeddings import EmbeddingProvider, SentenceTransformerEmbeddingProvider
from .validation import FarmerQueryValidator
from .vector_store import VectorRecord, VectorStore
from .storage_factory import make_vector_store
from ..time_range_filter import parse_time_window, TimeWindow, utc_sort_key
from ..model3_question_rules import (
    INTENT_STEPS, build_model3_matches, is_model3,
)


RESPONSE_VERSION = "semantic-retrieval-response/v0.1"


class QueryContextNotFoundError(LookupError):
    def __init__(self, missing_refs: list[str]) -> None:
        super().__init__("A referenced context payload was not found.")
        self.missing_refs = missing_refs


class QueryIdConflictError(ValueError):
    pass


@dataclass(frozen=True)
class RankedRecord:
    record: VectorRecord
    similarity: float


class SemanticMatchingService:
    def __init__(
        self,
        settings: SemanticBackendSettings | None = None,
        validator: FarmerQueryValidator | None = None,
        embedder: EmbeddingProvider | None = None,
        vector_store: VectorStore | None = None,
    ) -> None:
        self.settings = settings or SemanticBackendSettings.from_env()
        self.validator = validator or FarmerQueryValidator()
        self.embedder = embedder or SentenceTransformerEmbeddingProvider(
            self.settings.embedding_model
        )
        self.vector_store = vector_store if vector_store is not None else make_vector_store(self.settings)
        self._query_cache: dict[str, tuple[str, dict[str, Any]]] = {}

    def query(self, request: Any) -> dict[str, Any]:
        validated = self.validator.validate(request)
        digest = _stable_digest(validated)
        request_id = validated["request_id"]
        cached = self._query_cache.get(request_id)
        if cached:
            if cached[0] != digest:
                raise QueryIdConflictError("request_id was reused with different content")
            return cached[1]

        refs = set(validated["scope"]["context_payload_refs"])
        missing_refs = sorted(refs - self.vector_store.payload_ids())
        if missing_refs:
            raise QueryContextNotFoundError(missing_refs)

        query_vectors = self.embedder.embed([validated["question"]["question_text"]])
        if len(query_vectors) != 1:
            raise RuntimeError("Embedding provider returned an unexpected query vector count")
        records = self.vector_store.list_records()
        window = parse_time_window(validated)
        model3_exists = any(is_model3(item.metadata) for item in records)
        model3_intent = validated['question']['intent'] in INTENT_STEPS
        if window is not None:
            # Opt-in extension: filter the complete matching set first, then
            # sort newest-first, then paginate. Never page the old top-five.
            if model3_exists and model3_intent:
                model3_all, _ = build_model3_matches(
                    records, validated, max(len(records), 1))
                legacy = self._rank(validated, query_vectors[0], refs,
                                    exclude_model3=True, window=window)
                combined = model3_all + [
                    _project_match(item, rank + 1, validated.get('topic_filters', []))
                    for rank, item in enumerate(legacy)
                ]
            else:
                ranked = self._rank(validated, query_vectors[0], refs, window=window)
                combined = [_project_match(item, rank + 1, validated.get('topic_filters', []))
                            for rank, item in enumerate(ranked)]
            combined.sort(key=lambda item: (utc_sort_key(item.get('observed_at', '')),
                     item.get('context_payload_id', '')), reverse=True)
            if validated['question']['intent'] in (
                    'detect_isolation', 'check_lameness', 'summarize_latest_observation'):
                combined = combined[:1]
            found = len(combined)
            matches = combined[window.offset:window.offset + window.limit]
            for rank, match in enumerate(matches, window.offset + 1):
                match['rank'] = rank
                match['match_id'] = f'match_semantic_{rank}_{match["context_payload_id"]}'
            response = _build_response(validated, matches, found, bool(refs),
                                       strategy='metadata_filter' if model3_intent else None)
            next_offset = window.offset + len(matches)
            response['retrieval']['truncated'] = next_offset < found
            response['retrieval']['pagination'] = {
                'offset': window.offset, 'limit': window.limit,
                'next_offset': next_offset if next_offset < found else None,
            }
            response['retrieval']['time_range'] = window.describe()
        elif model3_exists and model3_intent:
            # Model 3's eight steps are fixed-format, structured source evidence.
            # Never treat generic cosine similarity as proof of isolation,
            # lameness or a review-worthy event.
            model3_matches, model3_count = build_model3_matches(
                records, validated, self.settings.query_max_results,
            )
            legacy_ranked = self._rank(validated, query_vectors[0], refs, exclude_model3=True)
            matches = model3_matches[:self.settings.query_max_results]
            remaining = self.settings.query_max_results - len(matches)
            for item in legacy_ranked[:remaining]:
                matches.append(_project_match(item, len(matches)+1, validated.get('topic_filters', [])))
            response = _build_response(
                validated, matches, model3_count + len(legacy_ranked), bool(refs),
                strategy='metadata_filter' if not legacy_ranked else None,
            )
        else:
            ranked = self._rank(validated, query_vectors[0], refs)
            matches = [
                _project_match(item, rank, validated.get("topic_filters", []))
                for rank, item in enumerate(ranked[: self.settings.query_max_results], 1)
            ]
            response = _build_response(validated, matches, len(ranked), bool(refs))
        self._query_cache[request_id] = (digest, response)
        return response

    def _rank(
        self, request: dict[str, Any], query_vector: list[float], refs: set[str],
        exclude_model3: bool = False,
        window: TimeWindow | None = None,
    ) -> list[RankedRecord]:
        scope = request["scope"]
        requested_topics = set(request.get("topic_filters", []))
        best_by_payload: dict[str, RankedRecord] = {}
        for record in self.vector_store.list_records():
            metadata = record.metadata
            if exclude_model3 and is_model3(metadata):
                continue
            payload_id = metadata["context_payload_id"]
            if refs and payload_id not in refs:
                continue
            if scope.get("mission_id") and metadata.get("mission_id") != scope["mission_id"]:
                continue
            if scope.get("session_id") and metadata.get("session_id") != scope["session_id"]:
                continue
            if request.get("profile_id") and metadata.get("profile_id") != request["profile_id"]:
                continue
            if window and not window.contains(metadata.get('observed_at', '')):
                continue
            record_topics = set(metadata.get("queryable_topics", []))
            if requested_topics and not requested_topics.intersection(record_topics):
                continue
            if metadata.get("embedding_model") != self.embedder.model_name:
                continue
            similarity = cosine_similarity(query_vector, record.vector)
            if similarity < self.settings.similarity_threshold:
                continue
            candidate = RankedRecord(record, similarity)
            previous = best_by_payload.get(payload_id)
            if previous is None or candidate.similarity > previous.similarity:
                best_by_payload[payload_id] = candidate
        return sorted(
            best_by_payload.values(),
            key=lambda item: (
                -item.similarity,
                item.record.metadata["context_payload_id"],
                item.record.vector_id,
            ),
        )


def cosine_similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        raise RuntimeError("Query and stored embedding dimensions do not match")
    left_norm = math.sqrt(sum(value * value for value in left))
    right_norm = math.sqrt(sum(value * value for value in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    raw = sum(a * b for a, b in zip(left, right, strict=True)) / (left_norm * right_norm)
    return max(0.0, min(1.0, raw))


def _project_match(
    ranked: RankedRecord, rank: int, requested_topics: list[str]
) -> dict[str, Any]:
    record = ranked.record
    metadata = record.metadata
    available_topics = list(metadata.get("queryable_topics", []))
    matched_topics = [topic for topic in requested_topics if topic in available_topics]
    if not matched_topics:
        matched_topics = available_topics[:1]
    payload_id = metadata["context_payload_id"]
    return {
        "match_id": f"match_semantic_{rank}_{payload_id}",
        "rank": rank,
        "context_payload_id": payload_id,
        "context": {
            "mission_id": metadata.get("mission_id"),
            "session_id": metadata.get("session_id"),
        },
        "profile_id": metadata["profile_id"],
        "observed_at": metadata["observed_at"],
        "matched_topics": matched_topics,
        "similarity_score": round(ranked.similarity, 6),
        "summary": {"text": record.text, "language": metadata["language"]},
        "observation_matches": [],
        "related_events": [
            {"event_id": event_id} for event_id in metadata.get("event_refs", [])
        ],
        "evidence_refs": [],
        "source": {
            "source_id": metadata["source_id"],
            "source_type": metadata.get("source_type", "unknown"),
        },
        "location": metadata.get("location"),
    }


def _build_response(
    request: dict[str, Any], matches: list[dict[str, Any]], matched_count: int, exact_refs: bool,
    strategy: str | None = None,
) -> dict[str, Any]:
    query = {
        "question_id": request["question"]["question_id"],
        "intent": request["question"]["intent"],
        "domain": request["domain"],
        "language": request["language"],
    }
    if "profile_id" in request:
        query["profile_id"] = request["profile_id"]
    return {
        "schema_version": RESPONSE_VERSION,
        "response_id": f"retrieval_response_{_stable_digest(request)}",
        "request_id": request["request_id"],
        "generated_at": _utc_now(),
        "status": "matches_found" if matches else "no_matches",
        "query": query,
        "scope": request["scope"],
        "retrieval": {
            "strategy": strategy or ("hybrid" if exact_refs else "semantic"),
            "matched_count": matched_count,
            "returned_count": len(matches),
            "truncated": matched_count > len(matches),
        },
        "matches": matches,
        "answer": {
            "mode": "none",
            "language": request["language"],
            "supporting_match_refs": [match["match_id"] for match in matches],
            "reason": "answer_generation_not_configured" if matches else "insufficient_evidence",
        },
    }


def _stable_digest(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
