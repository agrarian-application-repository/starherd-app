"""Small embedding interface and sentence-transformers implementation."""

from __future__ import annotations

import os
from typing import Protocol, Sequence


class EmbeddingProvider(Protocol):
    @property
    def model_name(self) -> str: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class SentenceTransformerEmbeddingProvider:
    """Lazy wrapper so startup does not load or download the model unnecessarily."""

    def __init__(
        self, model_name: str, *, local_files_only: bool = False,
        model_identity: str | None = None,
    ) -> None:
        self._model_name = model_name
        self._model_identity = model_identity or model_name
        self._local_files_only = local_files_only
        self._model = None

    @property
    def model_name(self) -> str:
        return self._model_identity

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            if self._model is None:
                # sentence-transformers uses PyTorch here. Prevent an unrelated
                # TensorFlow/Keras installation from breaking provider import.
                os.environ.setdefault("USE_TF", "0")
                from sentence_transformers import SentenceTransformer

                options = {"local_files_only": True, "device": "cpu"} if self._local_files_only else {}
                self._model = SentenceTransformer(self._model_name, **options)
            vectors = self._model.encode(
                list(texts),
                convert_to_numpy=True,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            return [[float(value) for value in vector] for vector in vectors]
        except Exception as error:
            raise RuntimeError(
                "Configured sentence-transformers provider failed; verify the installed "
                "dependencies and embedding model availability"
            ) from error
