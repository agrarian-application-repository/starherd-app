"""Offline testbed startup checks; the existing demo keeps its lazy startup."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path

from .main import create_app
from .semantic_backend.config import SemanticBackendSettings
from .semantic_backend.embeddings import SentenceTransformerEmbeddingProvider
from .semantic_backend.ingestion import ContextIngestionService


def validate_model(model_path: Path) -> dict:
    if not model_path.is_absolute() or not model_path.is_dir():
        raise RuntimeError("Bundled model path is missing: check STAR_HERD_EMBEDDING_MODEL; no download is attempted")
    try:
        manifest = json.loads((model_path / "model-manifest.json").read_text())
        if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
            raise ValueError("Invalid model manifest")
        for filename, expected in manifest["files"].items():
            path = (model_path / filename).resolve()
            if not path.is_relative_to(model_path.resolve()):
                raise ValueError("Invalid model file path")
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError(f"Model checksum mismatch: {filename}")
        for required in ("model.safetensors", "tokenizer.json", "modules.json", "1_Pooling/config.json"):
            if required not in manifest["files"]:
                raise ValueError(f"Missing model file: {required}")
        if not manifest["revision"] or not manifest["model_id"]:
            raise ValueError("Missing model identity")
        if not isinstance(manifest.get("dimensions"), int) or manifest["dimensions"] <= 0:
            raise ValueError("Invalid embedding dimension")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"Bundled model validation failed: {error}; restore the release image") from error
    return manifest


def validate_storage(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".startup-probe-", dir=path.parent) as probe:
            probe.write(b"storage-check")
            probe.flush()
            os.fsync(probe.fileno())
        if path.exists() and not os.access(path, os.W_OK):
            raise PermissionError("Existing vector store is not writable")
    except OSError as error:
        raise RuntimeError(
            f"Semantic data volume is not writable at {path.parent}; "
            "use the supplied named volume or grant the runtime UID/GID access"
        ) from error


def create_testbed_app():
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", USE_TF="0")
    settings = SemanticBackendSettings.from_env()
    manifest = validate_model(Path(settings.embedding_model))
    validate_storage(settings.vector_store_path)
    identity = f"{manifest['model_id']}@{manifest['revision']}"
    embedder = SentenceTransformerEmbeddingProvider(
        settings.embedding_model, local_files_only=True, model_identity=identity,
    )
    vectors = embedder.embed(["STAR-HERD offline readiness check"])
    if len(vectors) != 1 or len(vectors[0]) != manifest["dimensions"]:
        raise RuntimeError("Bundled model returned an unexpected embedding dimension")
    service = ContextIngestionService(settings=settings, embedder=embedder)
    service.vector_store.list_records()
    logging.getLogger("uvicorn.error").info(
        "Offline model ready: %s; local_path=%s; data_volume_writable=true",
        identity, settings.embedding_model,
    )
    return create_app(ingestion_service=service, serve_demo=False)
