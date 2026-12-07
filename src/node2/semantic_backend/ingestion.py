"""Context validation, text extraction, embedding, and vector persistence."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from .chunking import chunk_retrieval_text, extract_retrieval_text
from .config import SemanticBackendSettings
from .embeddings import EmbeddingProvider, SentenceTransformerEmbeddingProvider
from .validation import StarHerdContextValidator
from .vector_store import VectorRecord, VectorStore
from .storage_factory import make_vector_store
from ..model3_question_rules import is_model3, model3_step_id


VECTOR_METADATA_VERSION = "semantic-context-vector/v0.2"


@dataclass(frozen=True)
class IngestionResult:
    context_payload_id: str
    status: str
    chunk_count: int
    embedding_model: str


class ContextIngestionService:
    def __init__(
        self,
        settings: SemanticBackendSettings | None = None,
        validator: StarHerdContextValidator | None = None,
        embedder: EmbeddingProvider | None = None,
        vector_store: VectorStore | None = None,
    ) -> None:
        self.settings = settings or SemanticBackendSettings.from_env()
        self.validator = validator or StarHerdContextValidator()
        self.embedder = embedder or SentenceTransformerEmbeddingProvider(
            self.settings.embedding_model
        )
        self.vector_store = vector_store if vector_store is not None else make_vector_store(self.settings)

    def ingest(self, payload: Any) -> IngestionResult:
        validated = self.validator.validate(payload)
        payload_id = validated["context_payload_id"]
        fingerprint = _fingerprint(
            validated,
            self.embedder.model_name,
            self.settings.chunk_max_words,
            self.settings.chunk_overlap_words,
        )
        if getattr(self.vector_store, 'requires_source_document', False):
            # In CDS mode, consult the durable operation receipt before ACKing.
            # A reused message ID with changed content must fail closed.
            if self.vector_store.acknowledged_replay(validated, fingerprint):
                return IngestionResult(payload_id, "unchanged", 0, self.embedder.model_name)
        elif self.vector_store.payload_fingerprint(payload_id) == fingerprint:
            return IngestionResult(payload_id, "unchanged", 0, self.embedder.model_name)

        chunks = chunk_retrieval_text(
            extract_retrieval_text(validated),
            max_words=self.settings.chunk_max_words,
            overlap_words=self.settings.chunk_overlap_words,
        )
        vectors = self.embedder.embed([chunk.text for chunk in chunks])
        if len(vectors) != len(chunks):
            raise RuntimeError("Embedding provider returned an unexpected vector count")

        context = validated["context"]
        # Explicit step provenance survives embeddings and storage. Old Model 3
        # records remain readable via the stable observation ID suffix.
        source_id = validated['source']['source_id']
        records = [
            VectorRecord(
                vector_id=_vector_id(payload_id, chunk.index),
                vector=vector,
                text=chunk.text,
                metadata={
                    "context_payload_id": payload_id,
                    "mission_id": context["mission_id"],
                    "session_id": context["session_id"],
                    "generated_at": validated["generated_at"],
                    "observed_at": validated["observed_at"],
                    "profile_id": validated["profile_id"],
                    "language": validated["summary"]["language"],
                    "queryable_topics": list(validated["queryable_topics"]),
                    "event_refs": list(chunk.event_refs),
                    "source_id": validated["source"]["source_id"],
                    "source_type": validated["source"]["source_type"],
                    "location": validated["location"],
                    "uav_metadata": validated.get("extensions", {}).get("star_herd_model3", {}).get("uav_metadata"),
                    "source_kind": chunk.source_kind,
                    "model3_step_id": model3_step_id({"source_id": source_id, "source_kind": chunk.source_kind, "source_ref": chunk.source_ref}),
                    "source_ref": chunk.source_ref,
                    "chunk_index": chunk.index,
                    "embedding_model": self.embedder.model_name,
                    "metadata_version": VECTOR_METADATA_VERSION,
                },
            )
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]
        # CDS must persist the validated source context as well as its vectors.
        # Existing JSON/SQLite stores keep their untouched VectorStore methods.
        if getattr(self.vector_store, "requires_source_document", False):
            status = self.vector_store.replace_source_payload(
                payload_id, fingerprint, records, validated
            )
        else:
            status = self.vector_store.replace_payload(payload_id, fingerprint, records)
        return IngestionResult(payload_id, status, len(records), self.embedder.model_name)


def _fingerprint(
    payload: dict[str, Any], model_name: str, max_words: int, overlap_words: int
) -> str:
    fingerprint_input = {
        "payload": payload,
        "vector_metadata_version": VECTOR_METADATA_VERSION,
        "embedding_model": model_name,
        "chunk_max_words": max_words,
        "chunk_overlap_words": overlap_words,
    }
    canonical = json.dumps(
        fingerprint_input, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _vector_id(payload_id: str, chunk_index: int) -> str:
    digest = hashlib.sha256(f"{payload_id}:{chunk_index}".encode("utf-8")).hexdigest()[:24]
    return f"context_vector_{digest}"
