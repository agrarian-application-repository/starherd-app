"""Replaceable vector-store boundary with a local JSON implementation."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class VectorRecord:
    vector_id: str
    vector: list[float]
    text: str
    metadata: dict[str, Any]


class VectorStore(Protocol):
    def payload_fingerprint(self, payload_id: str) -> str | None: ...

    def replace_payload(
        self, payload_id: str, fingerprint: str, records: list[VectorRecord]
    ) -> str: ...

    def list_records(self) -> list[VectorRecord]: ...

    def payload_ids(self) -> set[str]: ...


class InMemoryVectorStore:
    def __init__(self) -> None:
        self.fingerprints: dict[str, str] = {}
        self.records: dict[str, VectorRecord] = {}

    def payload_fingerprint(self, payload_id: str) -> str | None:
        return self.fingerprints.get(payload_id)

    def replace_payload(self, payload_id: str, fingerprint: str, records: list[VectorRecord]) -> str:
        previous = self.fingerprints.get(payload_id)
        if previous == fingerprint:
            return "unchanged"
        self.records = {
            key: value
            for key, value in self.records.items()
            if value.metadata["context_payload_id"] != payload_id
        }
        self.records.update({record.vector_id: record for record in records})
        self.fingerprints[payload_id] = fingerprint
        return "created" if previous is None else "updated"

    def list_records(self) -> list[VectorRecord]:
        return list(self.records.values())

    def payload_ids(self) -> set[str]:
        return set(self.fingerprints)


class JsonVectorStore:
    """Atomic local persistence suitable for the MVP and replaceable in testbed config."""

    _FORMAT_VERSION = "star-herd-vector-store/v0.1"

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()

    def payload_fingerprint(self, payload_id: str) -> str | None:
        with self._lock:
            return self._read()["payload_fingerprints"].get(payload_id)

    def replace_payload(self, payload_id: str, fingerprint: str, records: list[VectorRecord]) -> str:
        with self._lock:
            data = self._read()
            previous = data["payload_fingerprints"].get(payload_id)
            if previous == fingerprint:
                return "unchanged"
            data["vectors"] = [
                record
                for record in data["vectors"]
                if record["metadata"]["context_payload_id"] != payload_id
            ]
            data["vectors"].extend(asdict(record) for record in records)
            data["payload_fingerprints"][payload_id] = fingerprint
            self._write(data)
            return "created" if previous is None else "updated"

    def list_records(self) -> list[VectorRecord]:
        with self._lock:
            return [VectorRecord(**record) for record in self._read()["vectors"]]

    def payload_ids(self) -> set[str]:
        with self._lock:
            return set(self._read()["payload_fingerprints"])

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "format_version": self._FORMAT_VERSION,
                "payload_fingerprints": {},
                "vectors": [],
            }
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if data.get("format_version") != self._FORMAT_VERSION:
            raise RuntimeError(f"Unsupported vector store format in {self.path}")
        return data

    def _write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary_name = tempfile.mkstemp(
            prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as temporary:
                json.dump(data, temporary, ensure_ascii=False, separators=(",", ":"))
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_name, self.path)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)
