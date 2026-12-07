"""Deterministic extraction and word-window chunking for context payloads."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class RetrievalText:
    source_kind: str
    source_ref: str | None
    text: str
    event_refs: tuple[str, ...]


@dataclass(frozen=True)
class TextChunk:
    index: int
    source_kind: str
    source_ref: str | None
    text: str
    event_refs: tuple[str, ...]


def extract_retrieval_text(payload: dict[str, Any]) -> list[RetrievalText]:
    """Extract the payload summary first, then observations in payload order."""

    payload_events = tuple(payload.get("event_refs", []))
    extracted = [
        RetrievalText(
            source_kind="summary",
            source_ref=None,
            text=_normalize(payload["summary"]["text"]),
            event_refs=payload_events,
        )
    ]
    for observation in payload["observations"]:
        events = tuple(dict.fromkeys((*payload_events, *observation.get("event_refs", []))))
        extracted.append(
            RetrievalText(
                source_kind="observation",
                source_ref=observation["observation_id"],
                text=_normalize(observation["summary"]),
                event_refs=events,
            )
        )
    return extracted


def chunk_retrieval_text(
    entries: list[RetrievalText], max_words: int = 128, overlap_words: int = 24
) -> list[TextChunk]:
    """Split each source independently into fixed word windows with overlap."""

    if max_words <= 0 or overlap_words < 0 or overlap_words >= max_words:
        raise ValueError("chunk sizes require max_words > overlap_words >= 0")
    chunks: list[TextChunk] = []
    step = max_words - overlap_words
    for entry in entries:
        words = entry.text.split(" ")
        for start in range(0, len(words), step):
            window = words[start : start + max_words]
            if not window:
                break
            chunks.append(
                TextChunk(
                    index=len(chunks),
                    source_kind=entry.source_kind,
                    source_ref=entry.source_ref,
                    text=" ".join(window),
                    event_refs=entry.event_refs,
                )
            )
            if start + max_words >= len(words):
                break
    return chunks


def _normalize(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()
