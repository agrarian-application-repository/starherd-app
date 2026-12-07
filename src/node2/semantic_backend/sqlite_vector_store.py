"""Optional transactional SQLite vector store (stdlib; no database server).

Keeps each vector row and payload fingerprint independently. The original JSON
store remains the default; migration never modifies or deletes it.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path

from .vector_store import VectorRecord

SCHEMA = '''
CREATE TABLE IF NOT EXISTS payloads (
  payload_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vectors (
  vector_id TEXT PRIMARY KEY, payload_id TEXT NOT NULL,
  text TEXT NOT NULL, vector_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
  mission_id TEXT, observed_at TEXT, step_id INTEGER,
  FOREIGN KEY(payload_id) REFERENCES payloads(payload_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS vectors_mission_date ON vectors(mission_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS vectors_payload ON vectors(payload_id);
'''


class SQLiteVectorStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._db() as connection:
            connection.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('PRAGMA busy_timeout=10000')
        connection.execute('PRAGMA synchronous=FULL')
        return connection

    @contextmanager
    def _db(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def payload_fingerprint(self, payload_id: str) -> str | None:
        with self._lock, self._connect() as connection:
            row = connection.execute('SELECT fingerprint FROM payloads WHERE payload_id=?', (payload_id,)).fetchone()
            return row[0] if row else None

    def replace_payload(self, payload_id: str, fingerprint: str, records: list[VectorRecord]) -> str:
        if any(record.metadata.get('context_payload_id') != payload_id for record in records):
            raise ValueError('Vector record belongs to a different context payload')
        with self._lock, self._connect() as connection:
            connection.execute('BEGIN IMMEDIATE')
            row = connection.execute('SELECT fingerprint FROM payloads WHERE payload_id=?', (payload_id,)).fetchone()
            previous = row[0] if row else None
            if previous == fingerprint:
                return 'unchanged'
            connection.execute('DELETE FROM vectors WHERE payload_id=?', (payload_id,))
            connection.execute('INSERT INTO payloads(payload_id,fingerprint) VALUES (?,?) '
                               'ON CONFLICT(payload_id) DO UPDATE SET fingerprint=excluded.fingerprint',
                               (payload_id, fingerprint))
            for record in records:
                m = record.metadata
                connection.execute('INSERT INTO vectors VALUES (?,?,?,?,?,?,?,?)', (
                    record.vector_id, payload_id, record.text,
                    json.dumps(record.vector, separators=(',', ':')),
                    json.dumps(m, ensure_ascii=False, separators=(',', ':')),
                    m.get('mission_id'), m.get('observed_at'), m.get('model3_step_id'),
                ))
            return 'created' if previous is None else 'updated'

    def list_records(self) -> list[VectorRecord]:
        with self._lock, self._connect() as connection:
            rows = connection.execute('SELECT vector_id, vector_json, text, metadata_json FROM vectors ORDER BY vector_id').fetchall()
        return [VectorRecord(vector_id=row[0], vector=json.loads(row[1]),
                             text=row[2], metadata=json.loads(row[3])) for row in rows]

    def payload_ids(self) -> set[str]:
        with self._lock, self._connect() as connection:
            return {row[0] for row in connection.execute('SELECT payload_id FROM payloads')}

    def delete_payload(self, payload_id: str) -> bool:
        """Controlled per-observation deletion (not exposed over HTTP)."""
        with self._lock, self._connect() as connection:
            cursor = connection.execute('DELETE FROM payloads WHERE payload_id=?', (payload_id,))
            return bool(cursor.rowcount)


def migrate_json_to_sqlite(json_path: Path, sqlite_path: Path) -> tuple[int, int]:
    """Import a stopped JSON store; fail if destination already has any data."""
    source = json.loads(Path(json_path).read_text(encoding='utf-8'))
    if source.get('format_version') != 'star-herd-vector-store/v0.1':
        raise ValueError('Unexpected JSON vector-store format')
    destination = SQLiteVectorStore(sqlite_path)
    if destination.payload_ids():
        raise ValueError('SQLite destination is not empty; refusing to overwrite')
    grouped: dict[str, list[VectorRecord]] = {key: [] for key in source['payload_fingerprints']}
    for item in source['vectors']:
        record = VectorRecord(**item)
        pid = record.metadata['context_payload_id']
        if pid not in grouped:
            raise ValueError('Orphaned vector record')
        grouped[pid].append(record)
    for pid, records in grouped.items():
        destination.replace_payload(pid, source['payload_fingerprints'][pid], records)
    return len(grouped), sum(map(len, grouped.values()))

if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Non-destructive JSON-to-SQLite migration; stop Node 2 first')
    parser.add_argument('--from-json', type=Path, required=True)
    parser.add_argument('--to-sqlite', type=Path, required=True)
    args = parser.parse_args()
    if not args.from_json.is_file():
        parser.error('Source JSON vector file not found')
    if args.to_sqlite.exists():
        parser.error('Destination already exists; refusing to overwrite')
    payloads, vectors = migrate_json_to_sqlite(args.from_json, args.to_sqlite)
    print(f'[PASS] Copied {payloads} payloads and {vectors} vectors. Original JSON untouched.')
