"""Opt-in PostgreSQL/CDS implementation of the existing 5b VectorStore protocol.

Does not alter the wire schema, embeddings, retrieval, Q1-Q5 mapping, or local stores.
Schema provisioning is an explicit operator action, never a service side-effect.
An operation receipt and the context/vector records commit in the same transaction.
This is a proposed adapter, not an accepted AGRARIAN CDS contract.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .vector_store import VectorRecord

_IDENT = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_SSLMODES = {"verify-full", "verify-ca", "require", "disable"}


def _identifier(value: str, key: str) -> str:
    if not _IDENT.fullmatch(value):
        raise ValueError(f"{key} must be a lowercase PostgreSQL identifier")
    return value


@dataclass(frozen=True)
class PostgresVectorStoreConfig:
    host: str
    port: int
    database: str
    user: str
    password_file: Path
    namespace: str
    schema: str = 'star_herd_app'
    sslmode: str = 'verify-full'
    sslrootcert: Path | None = None
    connect_timeout: int = 5

    @classmethod
    def from_env(cls) -> 'PostgresVectorStoreConfig':
        def need(name: str) -> str:
            value = os.getenv(name, '').strip()
            if not value or '\x00' in value:
                raise ValueError(f'Missing or invalid {name}')
            return value

        host = need('STAR_HERD_CDS_HOST')
        if any(c in host for c in ' /:@,;\\'):
            raise ValueError('STAR_HERD_CDS_HOST must be a single IP or DNS hostname')
        port_text = need('STAR_HERD_CDS_PORT')
        if not port_text.isdecimal() or not (1 <= int(port_text) <= 65535):
            raise ValueError('Invalid STAR_HERD_CDS_PORT')
        database = need('STAR_HERD_CDS_DATABASE')
        user = need('STAR_HERD_CDS_USER')
        if any(c in database + user for c in '\x00\n\r'):
            raise ValueError('Invalid CDS database/user')
        password_file = Path(need('STAR_HERD_CDS_PASSWORD_FILE'))
        if not password_file.is_file():
            raise ValueError('STAR_HERD_CDS_PASSWORD_FILE must point to an existing private file')
        namespace = need('STAR_HERD_CDS_NAMESPACE')
        if len(namespace) > 128:
            raise ValueError('STAR_HERD_CDS_NAMESPACE exceeds 128 characters')
        schema = _identifier(os.getenv('STAR_HERD_CDS_SCHEMA', 'star_herd_app'), 'STAR_HERD_CDS_SCHEMA')
        sslmode = os.getenv('STAR_HERD_CDS_SSLMODE', 'verify-full').lower()
        if sslmode not in _SSLMODES:
            raise ValueError('Invalid STAR_HERD_CDS_SSLMODE')
        ca = os.getenv('STAR_HERD_CDS_SSLROOTCERT')
        root = Path(ca) if ca else None
        if sslmode in ('verify-full', 'verify-ca') and (root is None or not root.is_file()):
            raise ValueError('CDS TLS verification requires STAR_HERD_CDS_SSLROOTCERT')
        timeout_text = os.getenv('STAR_HERD_CDS_CONNECT_TIMEOUT', '5')
        if not timeout_text.isdecimal() or not (1 <= int(timeout_text) <= 30):
            raise ValueError('Invalid STAR_HERD_CDS_CONNECT_TIMEOUT')
        return cls(host, int(port_text), database, user, password_file,
                   namespace, schema, sslmode, root, int(timeout_text))

    def kwargs(self) -> dict:
        # No URL/DSN assembly or secret exposure through object repr/logging.
        pwd = self.password_file.read_text(encoding='utf-8').rstrip('\r\n')
        if not pwd:
            raise ValueError('Empty CDS password file')
        kwargs = dict(host=self.host, port=self.port, dbname=self.database,
                      user=self.user, password=pwd, sslmode=self.sslmode,
                      gssencmode='disable', connect_timeout=self.connect_timeout,
                      application_name='star-herd-vector-store',
                      options='-c statement_timeout=15000')
        if self.sslrootcert is not None:
            kwargs['sslrootcert'] = str(self.sslrootcert)
        return kwargs




def _reject_ambient_libpq_overrides():
    # libpq can silently override the intended network target, certificate or
    # negotiation through ambient settings; refuse rather than misroute CDS.
    conflicting = {"PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS",
                   "PGSSLMODE", "PGSSLROOTCERT", "PGSSLCERT", "PGSSLKEY",
                   "PGREQUIRESSL", "PGGSSENCMODE"}
    present = sorted(k for k in conflicting if k in os.environ)
    if present:
        raise ValueError("Conflicting ambient libpq configuration: " + ", ".join(present))


def _driver():
    try:
        import psycopg
        from psycopg import sql
        from psycopg.types.json import Jsonb
        return psycopg, sql, Jsonb
    except ImportError:
        raise RuntimeError('CDS requires the separately packaged psycopg driver') from None


class CdsRevisionConflict(RuntimeError):
    """A changed context requires an explicit expected_revision."""


class CdsOperationConflict(RuntimeError):
    """A previously accepted Model 3 message ID was reused with different data."""


def _source_hash(payload: dict) -> str:
    """Stable over JSON key ordering; context already passed the validator."""
    value = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                       separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(value).hexdigest()


def _wire_operation(payload: dict) -> tuple[str, str] | None:
    """Stable operation key from validated Model3 message identity.

    The external context HMAC key authenticates the *role*. This does not
    implement 4b's separately scoped service-principal credentials.
    """
    ext = payload.get('extensions', {}).get('star_herd_model3', {})
    if not isinstance(ext, dict) or 'wire_message_id' not in ext:
        return None
    mid = ext['wire_message_id']
    mission = payload.get('context', {}).get('mission_id')
    if (not isinstance(mid, str) or not 1 <= len(mid) <= 128
            or not isinstance(mission, str) or not 1 <= len(mission) <= 128):
        raise ValueError('Model3 operation requires valid message and mission identifiers')
    operation_id = hashlib.sha256((mission + '\x00' + mid).encode('utf-8')).hexdigest()
    return ('model3-edge-hmac', operation_id)


def _receipt_decision(receipt, source_hash: str, fingerprint: str, payload_id: str) -> bool:
    """True means already committed; false means no receipt yet.

    A reused operation ID with changed payload or processing identity is a
    permanent conflict, not a retryable CDS outage.
    """
    if receipt is None:
        return False
    stored_source, stored_processing, stored_payload_id = receipt
    if ((stored_source, stored_processing, stored_payload_id)
            != (source_hash, fingerprint, payload_id)):
        raise CdsOperationConflict('Model3 operation_id was reused with changed payload or processing identity')
    return True



class PostgresVectorStore:
    """Versioned, namespace-scoped CDS storage for the 5b VectorStore interface.

    The validated context and vectors commit together. For Model 3 wire input,
    a durable operation receipt is committed in that same transaction.
    This intentionally retains 5b authenticated HMAC TCP framing rather than
    importing 4b's incompatible TCP envelope or principal authorization layer.
    """
    requires_source_document = True

    def __init__(self, config: PostgresVectorStoreConfig):
        self.config = config
        _identifier(config.schema, 'CDS schema')
        if not config.namespace or len(config.namespace) > 128:
            raise ValueError('CDS namespace is required (max 128 characters)')

    def _db(self):
        _reject_ambient_libpq_overrides()
        psycopg, _, _ = _driver()
        return psycopg.connect(**self.config.kwargs())

    def _table(self, name: str):
        _, sql, _ = _driver()
        return sql.Identifier(self.config.schema, name)

    def _checked_schema(self, cur):
        psycopg, sql, _ = _driver()
        cur.execute(sql.SQL('SELECT version FROM {}').format(self._table('star_herd_schema_version')))
        if cur.fetchall() != [(3,)]:
            raise RuntimeError('CDS schema version mismatch (expected 3)')

    def _lock_key(self, value: str) -> int:
        digest = hashlib.sha256((self.config.schema + '\x00' + self.config.namespace
                                + '\x00' + value).encode()).digest()
        return int.from_bytes(digest[:8], 'big', signed=True)

    def _lock_operation(self, cur, operation, payload_id: str):
        # Global acquisition order is operation first, context second.
        if operation is not None:
            cur.execute('SELECT pg_advisory_xact_lock(%s)',
                        (self._lock_key('op:' + operation[0] + ':' + operation[1]),))
        cur.execute('SELECT pg_advisory_xact_lock(%s)', (self._lock_key('context:' + payload_id),))

    def _read_receipt(self, cur, operation):
        if operation is None:
            return None
        _, sql, _ = _driver()
        cur.execute(sql.SQL('SELECT source_hash,processing_fingerprint,payload_id FROM {} '
                            'WHERE namespace=%s AND principal=%s AND operation_id=%s')
                    .format(self._table('star_herd_operation_receipts')),
                    (self.config.namespace, operation[0], operation[1]))
        return cur.fetchone()

    def _write_receipt(self, cur, operation, payload_id, source_hash, fingerprint, revision):
        if operation is None:
            return
        _, sql, _ = _driver()
        cur.execute(sql.SQL('INSERT INTO {} (namespace,principal,operation_id,payload_id,'
                            'source_hash,processing_fingerprint,accepted_revision) '
                            'VALUES (%s,%s,%s,%s,%s,%s,%s)')
                    .format(self._table('star_herd_operation_receipts')),
                    (self.config.namespace, operation[0], operation[1],payload_id,
                     source_hash,fingerprint,revision))

    def acknowledged_replay(self, payload: dict, fingerprint: str) -> bool:
        """Check durable receipt and repair missing receipts for old stored rows.

        Uses the same DB locks as insertion. No embeddings or extra writes are
        necessary when a matching validated context has already been committed.
        """
        if not isinstance(payload, dict):
            raise ValueError('Validated context document required')
        payload_id = payload['context_payload_id']
        operation = _wire_operation(payload)
        sourcehash = _source_hash(payload)
        psycopg, sql, _ = _driver()
        try:
            with self._db() as conn, conn.cursor() as cur:
                self._checked_schema(cur)
                self._lock_operation(cur, operation, payload_id)
                receipt = self._read_receipt(cur, operation)
                if _receipt_decision(receipt, sourcehash, fingerprint, payload_id):
                    # Confirm the acknowledged historical revision is still present.
                    cur.execute(sql.SQL('SELECT 1 FROM {} r JOIN {} o ON '
                          '(r.namespace,r.payload_id,r.revision)='
                          '(o.namespace,o.payload_id,o.accepted_revision) '
                          'WHERE o.namespace=%s AND o.principal=%s AND o.operation_id=%s '
                          'AND r.source_hash=%s AND r.processing_fingerprint=%s')
                          .format(self._table('star_herd_revisions'),
                                  self._table('star_herd_operation_receipts')),
                          (self.config.namespace, operation[0], operation[1],sourcehash,fingerprint))
                    if cur.fetchone() is None:
                        raise CdsOperationConflict('Committed operation receipt is missing its source revision')
                    return True
                cur.execute(sql.SQL('SELECT p.current_revision,p.fingerprint,r.source_hash FROM {} p '
                                    'JOIN {} r ON (r.namespace,r.payload_id,r.revision)='
                                    '(p.namespace,p.payload_id,p.current_revision) '
                                    'WHERE p.namespace=%s AND p.payload_id=%s')
                            .format(self._table('star_herd_payloads'),
                                    self._table('star_herd_revisions')),
                            (self.config.namespace,payload_id))
                row=cur.fetchone()
                if row is not None and row[1] == fingerprint and row[2] == sourcehash:
                    self._write_receipt(cur, operation,payload_id,sourcehash,fingerprint,row[0])
                    return True
                return False
        except psycopg.Error:
            raise RuntimeError('CDS acknowledgement lookup failed') from None

    def payload_fingerprint(self, payload_id: str) -> str | None:
        psycopg, sql, _ = _driver()
        try:
            with self._db() as conn, conn.cursor() as cur:
                self._checked_schema(cur)
                cur.execute(sql.SQL('SELECT fingerprint FROM {} WHERE namespace=%s AND payload_id=%s')
                            .format(self._table('star_herd_payloads')), (self.config.namespace, payload_id))
                row = cur.fetchone()
                return row[0] if row else None
        except psycopg.Error:
            raise RuntimeError('CDS fingerprint lookup failed') from None

    def replace_payload(self, payload_id: str, fingerprint: str, records: list[VectorRecord]) -> str:
        # Do NOT store vectors without their originating, validated context.
        raise ValueError('CDS requires replace_source_payload with validated source document')

    def replace_source_payload(self, payload_id: str, fingerprint: str,
                               records: list[VectorRecord], payload: dict,
                               *, expected_revision: int | None = None) -> str:
        if not isinstance(payload, dict) or payload.get('context_payload_id') != payload_id:
            raise ValueError('CDS source document must match context_payload_id')
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or not re.fullmatch(r'[0-9a-f]{64}', fingerprint):
            raise ValueError('Invalid processing fingerprint')
        if not records or any(r.metadata.get('context_payload_id') != payload_id for r in records):
            raise ValueError('Missing or unrelated CDS retrieval record')
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError('expected_revision must be a nonnegative integer')
        # Validate all JSON and vector data before acquiring the DB transaction.
        source_hash = _source_hash(payload)
        operation = _wire_operation(payload)
        for item in records:
            if not item.vector or any(type(x) not in (int,float) or not math.isfinite(x) for x in item.vector):
                raise ValueError('Embedding vector must contain finite numbers')
            json.dumps(item.metadata, allow_nan=False)
        psycopg, sql, Jsonb = _driver()
        ns = self.config.namespace
        p = self._table('star_herd_payloads')
        r = self._table('star_herd_revisions')
        v = self._table('star_herd_vectors')
        try:
            with self._db() as conn, conn.cursor() as cur:
                self._checked_schema(cur)
                self._lock_operation(cur, operation, payload_id)
                receipt = self._read_receipt(cur, operation)
                if _receipt_decision(receipt, source_hash, fingerprint, payload_id):
                    return 'unchanged'
                cur.execute(sql.SQL('SELECT current_revision,fingerprint FROM {} WHERE namespace=%s AND payload_id=%s FOR UPDATE')
                            .format(p), (ns, payload_id))
                current = cur.fetchone()
                revision = current[0] if current else 0
                if current and current[1] == fingerprint:
                    # No vector updates needed. Insert a receipt for a legacy
                    # already-stored operation only if its source also matches.
                    cur.execute(sql.SQL('SELECT source_hash FROM {} WHERE namespace=%s AND '
                                        'payload_id=%s AND revision=%s')
                                .format(r),(ns,payload_id,revision))
                    verified = cur.fetchone()
                    if verified is None or verified[0] != source_hash:
                        raise CdsOperationConflict('Stored processing fingerprint/source hash disagree')
                    self._write_receipt(cur,operation,payload_id,source_hash,fingerprint,revision)
                    return 'unchanged'
                if current and expected_revision != revision:
                    raise CdsRevisionConflict('CDS context correction needs explicit matching expected_revision')
                if not current and expected_revision not in (None, 0):
                    raise CdsRevisionConflict('CDS context does not exist at expected_revision')
                next_revision = revision + 1
                status = 'created' if current is None else 'updated'
                cur.execute(sql.SQL('INSERT INTO {} (namespace,payload_id,current_revision,fingerprint) '
                                    'VALUES (%s,%s,%s,%s) ON CONFLICT(namespace,payload_id) DO UPDATE SET '
                                    'current_revision=EXCLUDED.current_revision,fingerprint=EXCLUDED.fingerprint')
                            .format(p), (ns,payload_id,next_revision,fingerprint))
                cur.execute(sql.SQL('INSERT INTO {} (namespace,payload_id,revision,source_payload,source_hash,processing_fingerprint) '
                                    'VALUES (%s,%s,%s,%s,%s,%s)').format(r),
                            (ns,payload_id,next_revision,Jsonb(payload),source_hash,fingerprint))
                stmt = sql.SQL('INSERT INTO {} (namespace,payload_id,revision,vector_id,text,vector,metadata) '
                               'VALUES (%s,%s,%s,%s,%s,%s,%s)').format(v)
                for item in records:
                    cur.execute(stmt, (ns,payload_id,next_revision,item.vector_id,item.text,
                                       Jsonb(item.vector),Jsonb(item.metadata)))
                # No successful ACK before this transaction commits. The
                # receipt is atomic with the source and vector writes.
                self._write_receipt(cur,operation,payload_id,source_hash,fingerprint,next_revision)
            return status
        except psycopg.Error:
            raise RuntimeError('CDS context transaction failed') from None

    def list_records(self) -> list[VectorRecord]:
        psycopg, sql, _ = _driver()
        statement = sql.SQL('SELECT v.vector_id,v.vector,v.text,v.metadata FROM {} v '
                            'JOIN {} p ON (v.namespace,v.payload_id,v.revision)='
                            '(p.namespace,p.payload_id,p.current_revision) WHERE v.namespace=%s ORDER BY v.vector_id')
        try:
            with self._db() as conn, conn.cursor() as cur:
                self._checked_schema(cur)
                cur.execute(statement.format(self._table('star_herd_vectors'),
                                             self._table('star_herd_payloads')),(self.config.namespace,))
                rows = cur.fetchall()
                return [VectorRecord(vector_id=x[0],vector=x[1],text=x[2],metadata=x[3]) for x in rows]
        except psycopg.Error:
            raise RuntimeError('CDS retrieval failed') from None

    def payload_ids(self) -> set[str]:
        psycopg, sql, _ = _driver()
        try:
            with self._db() as conn, conn.cursor() as cur:
                self._checked_schema(cur)
                cur.execute(sql.SQL('SELECT payload_id FROM {} WHERE namespace=%s')
                            .format(self._table('star_herd_payloads')),(self.config.namespace,))
                return {x[0] for x in cur.fetchall()}
        except psycopg.Error:
            raise RuntimeError('CDS payload listing failed') from None


def migrate_schema(config: PostgresVectorStoreConfig) -> None:
    """Explicit operator command. Never runs on service startup.

    Must run only against the provisioned project DB after confirming grants.
    It refuses an existing incompatible schema version.
    """
    psycopg, sql, _ = _driver()
    s = _identifier(config.schema, 'CDS schema')
    q = lambda name: sql.Identifier(s, name)
    _reject_ambient_libpq_overrides()
    with psycopg.connect(**config.kwargs()) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL('CREATE SCHEMA IF NOT EXISTS {}').format(sql.Identifier(s)))
        cur.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {} (version integer PRIMARY KEY CHECK(version=3))')
                    .format(q('star_herd_schema_version')))
        cur.execute(sql.SQL('SELECT version FROM {}').format(q('star_herd_schema_version')))
        if cur.fetchall() not in ([], [(3,)]):
            raise RuntimeError('Incompatible existing CDS schema version; do not overwrite')
        cur.execute(sql.SQL('INSERT INTO {} (version) VALUES (3) ON CONFLICT DO NOTHING').format(q('star_herd_schema_version')))
        cur.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {} ('
                            'namespace TEXT NOT NULL,payload_id TEXT NOT NULL,current_revision BIGINT NOT NULL CHECK(current_revision>0),'
                            'fingerprint TEXT NOT NULL, PRIMARY KEY(namespace,payload_id))').format(q('star_herd_payloads')))
        cur.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {} ('
                            'namespace TEXT NOT NULL,payload_id TEXT NOT NULL,revision BIGINT NOT NULL CHECK(revision>0),'
                            'source_payload JSONB NOT NULL,source_hash TEXT NOT NULL,processing_fingerprint TEXT NOT NULL,'
                            'accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),'
                            'PRIMARY KEY(namespace,payload_id,revision),'
                            'FOREIGN KEY(namespace,payload_id) REFERENCES {}(namespace,payload_id))')
                    .format(q('star_herd_revisions'),q('star_herd_payloads')))
        cur.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {} ('
                            'namespace TEXT NOT NULL,payload_id TEXT NOT NULL,revision BIGINT NOT NULL,vector_id TEXT NOT NULL,'
                            'text TEXT NOT NULL,vector JSONB NOT NULL,metadata JSONB NOT NULL,'
                            'PRIMARY KEY(namespace,payload_id,revision,vector_id),'
                            'FOREIGN KEY(namespace,payload_id,revision) REFERENCES {}(namespace,payload_id,revision))')
                    .format(q('star_herd_vectors'),q('star_herd_revisions')))
        cur.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {} ('
                            'namespace TEXT NOT NULL, principal TEXT NOT NULL, operation_id TEXT NOT NULL,'
                            'payload_id TEXT NOT NULL, source_hash TEXT NOT NULL,'
                            'processing_fingerprint TEXT NOT NULL, accepted_revision BIGINT NOT NULL,'
                            'accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),'
                            'PRIMARY KEY(namespace,principal,operation_id),'
                            'FOREIGN KEY(namespace,payload_id,accepted_revision) REFERENCES {}'
                            '(namespace,payload_id,revision))')
                    .format(q('star_herd_operation_receipts'),q('star_herd_revisions')))
        cur.execute(sql.SQL('CREATE INDEX IF NOT EXISTS {} ON {} (namespace,payload_id,revision)')
                    .format(sql.Identifier('star_herd_vectors_ns_payload_revision_idx'),q('star_herd_vectors')))

if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Explicit CDS schema migration; no automatic DDL')
    parser.add_argument('operation', choices=['migrate'])
    args = parser.parse_args()
    if os.getenv('STAR_HERD_VECTOR_STORE_BACKEND') != 'postgres':
        parser.error('STAR_HERD_VECTOR_STORE_BACKEND=postgres is required')
    migrate_schema(PostgresVectorStoreConfig.from_env())
    print('[PASS] CDS schema v3 migration completed')
