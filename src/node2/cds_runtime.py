"""Explicit CDS migrate/check/serve CLI for the separate Python 3.11 profile."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import socket

from .semantic_backend.cds import CdsSettings, CdsStore


def build_service(store):
    from .semantic_backend.cds_service import CdsService, load_principals
    from .semantic_backend.config import SemanticBackendSettings
    from .semantic_backend.embeddings import SentenceTransformerEmbeddingProvider
    from .testbed import validate_model

    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", USE_TF="0")
    settings = SemanticBackendSettings.from_env()
    manifest = validate_model(Path(settings.embedding_model))
    revision = os.environ.get("STAR_HERD_CDS_MODEL_REVISION")
    if not revision or revision != manifest["revision"]:
        raise ValueError("Explicit model revision must match the bundled manifest.")
    principals = load_principals(os.environ.get("STAR_HERD_CDS_SERVICES_FILE", ""))
    store.ready()  # Requires an explicitly migrated schema; serving never creates it.
    identity = manifest["model_id"] + "@" + revision
    embedder = SentenceTransformerEmbeddingProvider(settings.embedding_model,
        local_files_only=True, model_identity=identity)
    vectors = embedder.embed(["STAR-HERD CDS readiness"])
    if len(vectors) != 1 or len(vectors[0]) != manifest["dimensions"]:
        raise ValueError("Bundled model returned unexpected dimensions.")
    return CdsService(store, embedder, principals, model_revision=revision, settings=settings)


async def serve(service, host, port):
    from .semantic_backend.cds_server import CdsTcpServer
    server = CdsTcpServer(service)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    actual_port = await server.start(host, port)
    print(json.dumps({"status": "ready", "service": "star-herd-cds-tcp", "port": actual_port}), flush=True)
    try:
        await stop.wait()
    finally:
        await server.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["migrate", "check", "serve", "health"])
    parser.add_argument("--host", default=os.environ.get("STAR_HERD_TCP_BIND_ADDRESS", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=os.environ.get("STAR_HERD_TCP_PORT", "8000"))
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be from 1 to 65535")
    try:
        store = CdsStore(CdsSettings.from_env())
        if args.command == "migrate":
            store.migrate()
        elif args.command == "serve":
            asyncio.run(serve(build_service(store), args.host, args.port))
            return 0
        else:
            store.ready()
            if args.command == "health":
                with socket.create_connection(("127.0.0.1", args.port), timeout=3):
                    pass
        print(json.dumps({"status": "ok", "action": args.command}))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        print(json.dumps({"status": "error", "message": "CDS action failed; check private settings, explicit migration and bundled model."}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
