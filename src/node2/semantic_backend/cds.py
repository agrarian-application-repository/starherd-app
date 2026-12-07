"""Explicit CDS profile: transactional source/retrieval/history/receipt storage."""

from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import contextmanager
from dataclasses import dataclass

from .postgres import PostgresSettings, _check_ambient_configuration, _load_driver
from .vector_store import VectorRecord


class CdsError(RuntimeError):
    def __init__(self, code="cds_unavailable", message="CDS operation failed.", status=503):
        self.code, self.status = code, status
        super().__init__(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CdsSettings:
    postgres: PostgresSettings
    schema: str
    namespace: str

    def __post_init__(self):
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", self.schema) or self.schema in {"public", "pg_catalog", "information_schema"}:
            raise ValueError("CDS schema must be a dedicated application identifier.")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", self.namespace):
            raise ValueError("CDS namespace must be an explicit bounded identifier.")

    @classmethod
    def from_env(cls, environment=None):
        import os
        env = os.environ if environment is None else environment
        pg = PostgresSettings.from_env(env)
        if pg is None:
            raise ValueError("CDS profile requires explicitly enabled PostgreSQL settings.")
        return cls(pg, env.get("STAR_HERD_CDS_SCHEMA", ""), env.get("STAR_HERD_CDS_NAMESPACE", ""))


class CdsStore:
    def __init__(self, settings: CdsSettings):
        self.settings = settings

    @contextmanager
    def transaction(self, *, snapshot=False):
        import os
        _check_ambient_configuration(os.environ)
        driver = _load_driver()
        from psycopg import sql
        kwargs = self.settings.postgres.connection_kwargs()
        kwargs.update(application_name="star-herd-cds", options="-c search_path=pg_catalog -c statement_timeout=10000 -c lock_timeout=3000")
        try:
            with driver.connect(**kwargs) as connection:
                if snapshot:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                connection.execute("SET LOCAL synchronous_commit=on")
                connection.execute(sql.SQL("SET LOCAL search_path TO {}, pg_catalog").format(sql.Identifier(self.settings.schema)))
                yield connection
        except CdsError:
            raise
        except driver.Error:
            raise CdsError() from None

    def migrate(self):
        """Initialize only when explicitly requested by a migration command."""
        from psycopg import sql
        with self.transaction() as c:
            # Serialize initialization of the same schema,
            # including attempts from different namespaces.
            c.execute(
                "SELECT pg_catalog.pg_advisory_xact_lock("
                "pg_catalog.hashtextextended(%s,0))",
                ("star-herd-cds-migration:" + self.settings.schema,),
            )
            c.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(self.settings.schema)))
            c.execute("CREATE TABLE IF NOT EXISTS schema_version (version integer PRIMARY KEY CHECK(version=1))")
            versions = c.execute("SELECT version FROM schema_version").fetchall()
            if versions and versions != [(1,)]:
                raise CdsError("cds_schema_incompatible", "CDS schema version is incompatible.")
            c.execute("INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING")
            c.execute("""CREATE TABLE IF NOT EXISTS contexts (
                namespace text NOT NULL, context_id text NOT NULL, current_revision bigint NOT NULL,
                PRIMARY KEY(namespace,context_id))""")
            c.execute("""CREATE TABLE IF NOT EXISTS context_revisions (
                namespace text NOT NULL, context_id text NOT NULL, revision bigint NOT NULL CHECK(revision>0),
                payload jsonb NOT NULL, source_hash text NOT NULL, processing_hash text NOT NULL,
                accepted_at timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY(namespace,context_id,revision),
                FOREIGN KEY(namespace,context_id) REFERENCES contexts(namespace,context_id))""")
            c.execute("""CREATE TABLE IF NOT EXISTS retrieval_records (
                namespace text NOT NULL, context_id text NOT NULL, revision bigint NOT NULL,
                vector_id text NOT NULL, vector double precision[] NOT NULL, text text NOT NULL, metadata jsonb NOT NULL,
                PRIMARY KEY(namespace,context_id,revision,vector_id),
                FOREIGN KEY(namespace,context_id,revision) REFERENCES context_revisions(namespace,context_id,revision))""")
            c.execute("""CREATE TABLE IF NOT EXISTS ingestion_operations (
                namespace text NOT NULL, principal text NOT NULL, operation_id uuid NOT NULL,
                request_hash text NOT NULL, result jsonb NOT NULL,
                PRIMARY KEY(namespace,principal,operation_id))""")
            c.execute("""CREATE TABLE IF NOT EXISTS query_requests (
                namespace text NOT NULL, principal text NOT NULL, request_id text NOT NULL,
                request_hash text NOT NULL, PRIMARY KEY(namespace,principal,request_id))""")

    def ready(self):
        with self.transaction() as c:
            if c.execute("SELECT version FROM schema_version").fetchall() != [(1,)]:
                raise CdsError("cds_schema_incompatible", "CDS schema version is incompatible.")
            for statement in (
                "SELECT namespace,context_id,current_revision FROM contexts LIMIT 0",
                "SELECT namespace,context_id,revision,payload,source_hash,processing_hash FROM context_revisions LIMIT 0",
                "SELECT namespace,context_id,revision,vector_id,vector,text,metadata FROM retrieval_records LIMIT 0",
                "SELECT namespace,principal,operation_id,request_hash,result FROM ingestion_operations LIMIT 0",
                "SELECT namespace,principal,request_id,request_hash FROM query_requests LIMIT 0",
            ):
                c.execute(statement)

    def _receipt(self, c, principal, operation_id, request_hash, authorize):
        row = c.execute("SELECT request_hash,result FROM ingestion_operations WHERE namespace=%s AND principal=%s AND operation_id=%s",
                        (self.settings.namespace, principal, operation_id)).fetchone()
        if row:
            accepted = c.execute("SELECT payload FROM context_revisions WHERE namespace=%s AND context_id=%s AND revision=%s",
                                 (self.settings.namespace, row[1]["context_payload_id"], row[1]["accepted_revision"])).fetchone()
            if not accepted:
                raise CdsError("cds_integrity_error", "Committed operation is incomplete.")
            authorize(accepted[0])
            if row[0] != request_hash:
                raise CdsError("operation_conflict", "Operation ID was reused with different content.", 409)
            return row[1]

    def receipt(self, principal, operation_id, request_hash, authorize):
        with self.transaction() as c:
            return self._receipt(c, principal, operation_id, request_hash, authorize)

    def current(self, context_id, authorize):
        with self.transaction() as c:
            row = c.execute("""SELECT r.payload,r.source_hash,r.processing_hash FROM contexts x JOIN context_revisions r
                ON (r.namespace,r.context_id,r.revision)=(x.namespace,x.context_id,x.current_revision)
                WHERE x.namespace=%s AND x.context_id=%s""", (self.settings.namespace, context_id)).fetchone()
            if row:
                authorize(row[0])
            return row

    def ingest(self, *, principal, operation_id, payload, expected_revision, processing_hash, records, authorize, embedding_model):
        from psycopg.types.json import Jsonb
        ns, key = self.settings.namespace, payload["context_payload_id"]
        request_hash = digest({"payload": payload, "expected_revision": expected_revision})
        source_hash = digest(payload)
        with self.transaction() as c:
            # Stable DB locks, scoped by namespace, serialize both receipt and context races.
            for lock in (f"op:{ns}:{principal}:{operation_id}", f"context:{ns}:{key}"):
                c.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (lock,))
            existing = self._receipt(c, principal, operation_id, request_hash, authorize)
            if existing:
                return existing
            current = c.execute("""SELECT x.current_revision,r.source_hash,r.processing_hash,r.payload FROM contexts x
                JOIN context_revisions r ON (r.namespace,r.context_id,r.revision)=(x.namespace,x.context_id,x.current_revision)
                WHERE x.namespace=%s AND x.context_id=%s FOR UPDATE OF x""", (ns, key)).fetchone()
            revision = current[0] if current else 0
            if current:
                authorize(current[3])
            if expected_revision != revision and not (expected_revision == 0 and current and current[1] == source_hash):
                raise CdsError("revision_conflict", "Context changed; review the current revision before correcting it.", 409)
            if current and current[1] == source_hash:
                if current[2] != processing_hash:
                    raise CdsError("model_incompatible", "Stored processing identity requires an explicit rebuild.")
                status = "unchanged"
            else:
                status = "created" if not current else "updated"
                revision += 1
                if not records:
                    raise CdsError("invalid_vectors", "No valid retrieval records were prepared.")
                c.execute("""INSERT INTO contexts VALUES(%s,%s,%s) ON CONFLICT(namespace,context_id)
                    DO UPDATE SET current_revision=EXCLUDED.current_revision""", (ns, key, revision))
                c.execute("INSERT INTO context_revisions(namespace,context_id,revision,payload,source_hash,processing_hash) VALUES(%s,%s,%s,%s,%s,%s)",
                          (ns, key, revision, Jsonb(payload), source_hash, processing_hash))
                for record in records:
                    vector = record.vector
                    if not vector or any(type(v) not in {int, float} or not math.isfinite(v) for v in vector):
                        raise CdsError("invalid_vectors", "Embedding vectors must contain finite numeric values.")
                    c.execute("INSERT INTO retrieval_records VALUES(%s,%s,%s,%s,%s,%s,%s)",
                              (ns, key, revision, record.vector_id, vector, record.text, Jsonb(record.metadata)))
            result = {"context_payload_id": key, "status": status, "accepted_revision": revision,
                      "chunk_count": len(records) if status != "unchanged" else 0, "embedding_model": embedding_model}
            c.execute("INSERT INTO ingestion_operations VALUES(%s,%s,%s,%s,%s)",
                      (ns, principal, operation_id, request_hash, Jsonb(result)))
        # The context manager commits successfully before this value reaches the caller.
        return result

    def query_snapshot(self, principal, request, processing_identity, permitted, mission_ids, session_ids):
        ns = self.settings.namespace
        request_hash = digest(request)
        with self.transaction(snapshot=True) as c:
            c.execute("INSERT INTO query_requests VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                      (ns, principal, request["request_id"], request_hash))
            row = c.execute("SELECT request_hash FROM query_requests WHERE namespace=%s AND principal=%s AND request_id=%s",
                            (ns, principal, request["request_id"])).fetchone()
            if row[0] != request_hash:
                raise CdsError("id_conflict", "request_id was reused with different content.", 409)
            rows = c.execute("""SELECT r.payload,r.processing_hash,v.vector_id,v.vector,v.text,v.metadata
                FROM contexts x JOIN context_revisions r
                ON (r.namespace,r.context_id,r.revision)=(x.namespace,x.context_id,x.current_revision)
                JOIN retrieval_records v ON (v.namespace,v.context_id,v.revision)=(r.namespace,r.context_id,r.revision)
                WHERE x.namespace=%s
                AND (r.payload #>> '{context,mission_id}' IS NULL OR r.payload #>> '{context,mission_id}'=ANY(%s::text[]))
                AND (r.payload #>> '{context,session_id}' IS NULL OR r.payload #>> '{context,session_id}'=ANY(%s::text[]))
                AND (%s::text IS NULL OR r.payload #>> '{context,mission_id}'=%s)
                AND (%s::text IS NULL OR r.payload #>> '{context,session_id}'=%s)""",
                (ns, list(mission_ids), list(session_ids), request["scope"].get("mission_id"), request["scope"].get("mission_id"),
                 request["scope"].get("session_id"), request["scope"].get("session_id"))).fetchall()
            records, ids = [], set()
            for payload, processing_hash, vector_id, vector, text, metadata in rows:
                if not permitted(payload):
                    continue
                if processing_hash != processing_identity(payload):
                    raise CdsError("model_incompatible", "Stored processing identity requires an explicit rebuild.")
                if not vector or any(type(v) not in {int, float} or not math.isfinite(v) for v in vector):
                    raise CdsError("invalid_vectors", "Stored retrieval vectors are invalid.")
                records.append(VectorRecord(vector_id, list(vector), text, metadata))
                ids.add(payload["context_payload_id"])
            return records, ids
