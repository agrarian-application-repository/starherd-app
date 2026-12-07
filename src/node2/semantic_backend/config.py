"""Environment-backed configuration for the semantic backend."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .postgres_vector_store import PostgresVectorStoreConfig


DEFAULT_EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
DEFAULT_SIMILARITY_THRESHOLD = 0.35
DEFAULT_QUERY_MAX_RESULTS = 5


@dataclass(frozen=True)
class SemanticBackendSettings:
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    vector_store_path: Path = Path("data/semantic/context_vectors.json")
    chunk_max_words: int = 128
    chunk_overlap_words: int = 24
    similarity_threshold: float = DEFAULT_SIMILARITY_THRESHOLD
    query_max_results: int = DEFAULT_QUERY_MAX_RESULTS
    vector_store_backend: str = 'json'
    sqlite_store_path: Path = Path('data/semantic/context_vectors.sqlite')
    cds_config: PostgresVectorStoreConfig | None = None

    @classmethod
    def from_env(cls) -> "SemanticBackendSettings":
        backend = os.getenv('STAR_HERD_VECTOR_STORE_BACKEND', 'json').lower()
        if backend not in ('json', 'sqlite', 'postgres'):
            raise ValueError('STAR_HERD_VECTOR_STORE_BACKEND must be json, sqlite or postgres')
        settings = cls(
            embedding_model=os.getenv("STAR_HERD_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL),
            vector_store_path=Path(
                os.getenv("STAR_HERD_VECTOR_STORE_PATH", "data/semantic/context_vectors.json")
            ),
            chunk_max_words=_positive_int("STAR_HERD_CHUNK_MAX_WORDS", 128),
            chunk_overlap_words=_non_negative_int("STAR_HERD_CHUNK_OVERLAP_WORDS", 24),
            similarity_threshold=_bounded_float(
                "STAR_HERD_SIMILARITY_THRESHOLD", DEFAULT_SIMILARITY_THRESHOLD
            ),
            query_max_results=_positive_int(
                "STAR_HERD_QUERY_MAX_RESULTS", DEFAULT_QUERY_MAX_RESULTS
            ),
            vector_store_backend=backend,
            cds_config=PostgresVectorStoreConfig.from_env() if backend == 'postgres' else None,
            sqlite_store_path=Path(os.getenv('STAR_HERD_SQLITE_STORE_PATH',
                                           'data/semantic/context_vectors.sqlite')),
        )
        if settings.chunk_overlap_words >= settings.chunk_max_words:
            raise ValueError("STAR_HERD_CHUNK_OVERLAP_WORDS must be smaller than max words")
        if settings.query_max_results > 20:
            raise ValueError("STAR_HERD_QUERY_MAX_RESULTS must not exceed 20")
        return settings


def _positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero")
    return value


def _non_negative_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 0:
        raise ValueError(f"{name} must be zero or greater")
    return value


def _bounded_float(name: str, default: float) -> float:
    value = float(os.getenv(name, str(default)))
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"{name} must be between zero and one")
    return value
