"""Single storage selection boundary for ingestion and retrieval."""
from __future__ import annotations

from .config import SemanticBackendSettings
from .sqlite_vector_store import SQLiteVectorStore
from .vector_store import JsonVectorStore, VectorStore
from .postgres_vector_store import PostgresVectorStore


def make_vector_store(settings: SemanticBackendSettings) -> VectorStore:
    if settings.vector_store_backend == 'json':
        return JsonVectorStore(settings.vector_store_path)
    if settings.vector_store_backend == 'sqlite':
        return SQLiteVectorStore(settings.sqlite_store_path)
    if settings.vector_store_backend == 'postgres':
        if settings.cds_config is None:
            raise ValueError('CDS PostgreSQL configuration missing')
        return PostgresVectorStore(settings.cds_config)
    raise ValueError('Unsupported vector-store backend')
