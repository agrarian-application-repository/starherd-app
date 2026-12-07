"""Explicit CDS migration, readiness and serving commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import socket
import stat
import time

from .semantic_backend.cds import CdsSettings, CdsStore




# Optional manual CDS provisioning.
# Existing deployments continue to use immediate startup.

_MANUAL_REQUIRED = {
    "STAR_HERD_POSTGRES_HOST",
    "STAR_HERD_POSTGRES_PORT",
    "STAR_HERD_POSTGRES_DATABASE",
    "STAR_HERD_POSTGRES_USER",
    "STAR_HERD_POSTGRES_PASSWORD",
    "STAR_HERD_POSTGRES_CONNECT_TIMEOUT_SECONDS",
    "STAR_HERD_POSTGRES_SSLMODE",
    "STAR_HERD_CDS_SCHEMA",
    "STAR_HERD_CDS_NAMESPACE",
}

_MANUAL_OPTIONAL = {
    "STAR_HERD_POSTGRES_SSLROOTCERT",
    "STAR_HERD_POSTGRES_SSLCERT",
    "STAR_HERD_POSTGRES_SSLKEY",
}


def _runtime_directory():
    storage = os.environ.get(
        "STAR_HERD_CDS_RUNTIME_STORAGE", "shm"
    )

    roots = {
        "shm": Path("/dev/shm/star-herd-runtime"),
        "tmp": Path("/tmp/star-herd-runtime"),
    }

    if storage not in roots:
        raise ValueError("Unsupported runtime storage mode.")

    return roots[storage]


def _open_runtime_directory(directory):
    fd = os.open(
        directory,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )

    try:
        info = os.fstat(fd)

        if (
            info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise ValueError("Unsafe runtime directory.")

        return fd

    except BaseException:
        os.close(fd)
        raise


def _read_manual_settings(directory):
    directory_fd = _open_runtime_directory(directory)

    try:
        fd = os.open(
            "cds.json",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )

        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())

            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("Unsafe runtime file.")

            raw = stream.read(16385)

    finally:
        os.close(directory_fd)

    if len(raw) > 16384:
        raise ValueError("Runtime configuration too large.")

    values = json.loads(raw.decode("utf-8"))

    return _manual_settings_from_values(values)


def _manual_settings_from_values(values):

    if not isinstance(values, dict):
        raise ValueError("Invalid runtime configuration.")

    if not _MANUAL_REQUIRED.issubset(values):
        raise ValueError("Incomplete runtime configuration.")

    if set(values) - (_MANUAL_REQUIRED | _MANUAL_OPTIONAL):
        raise ValueError("Unsupported configuration field.")

    if not all(isinstance(v, str) for v in values.values()):
        raise ValueError("Invalid configuration value.")

    if len(
        values["STAR_HERD_POSTGRES_PASSWORD"].encode("utf-8")
    ) > 4096:
        raise ValueError("Password exceeds supported size.")

    # Prevent accidental mixing of manual and existing
    # PostgreSQL credential provisioning mechanisms.
    if any(
        key.startswith("STAR_HERD_POSTGRES_")
        or key in {"STAR_HERD_CDS_SCHEMA", "STAR_HERD_CDS_NAMESPACE"}
        for key in os.environ
    ):
        raise ValueError("Conflicting CDS configuration sources.")

    # Use a private mapping, not process-global environment.
    environment = dict(os.environ)
    environment.update(values)
    environment["STAR_HERD_POSTGRES_ENABLED"] = "true"

    return CdsSettings.from_env(environment)




def _publish_manual_configuration(directory, values):
    """Atomically create a private configuration file."""

    import secrets

    raw = (
        json.dumps(values, separators=(",", ":")) + chr(10)
    ).encode("utf-8")

    if len(raw) > 16384:
        raise ValueError("Runtime configuration too large.")

    directory.mkdir(mode=0o700, exist_ok=True)

    directory_fd = _open_runtime_directory(directory)

    temporary = ".cds-" + secrets.token_hex(16)
    created = False

    try:
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT |
            os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )

        created = True

        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())

        # Atomic publication without overwriting an
        # existing configuration file.
        os.link(
            temporary,
            "cds.json",
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
            follow_symlinks=False,
        )

    finally:
        try:
            if created:
                os.unlink(temporary, dir_fd=directory_fd)
        finally:
            os.close(directory_fd)


def _provision_manual_settings():
    """Interactive credential entry without secret logging."""

    import getpass
    import sys
    import warnings

    from .semantic_backend.postgres import check_connection

    if os.environ.get(
        "STAR_HERD_CDS_STARTUP_MODE", "immediate"
    ) != "manual":
        raise ValueError("Manual startup mode is not enabled.")

    if not sys.stdin.isatty():
        raise ValueError("Interactive terminal required.")

    directory = _runtime_directory()
    directory.mkdir(mode=0o700, exist_ok=True)

    fd = _open_runtime_directory(directory)

    try:
        try:
            os.stat("cds.json", dir_fd=fd,
                    follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError(
                "Runtime configuration already exists."
            )
    finally:
        os.close(fd)

    def ask(prompt, default=None):

        suffix = f" [{default}]" if default else ""

        value = input(prompt + suffix + ": ").strip()

        return value or (default or "")

    print("STAR-HERD manual CDS provisioning")
    print("Credentials will not be printed or exported.")

    values = {
        "STAR_HERD_POSTGRES_HOST":
            ask("PostgreSQL host"),
        "STAR_HERD_POSTGRES_PORT":
            ask("PostgreSQL port", "5432"),
        "STAR_HERD_POSTGRES_DATABASE":
            ask("Database name"),
        "STAR_HERD_POSTGRES_USER":
            ask("Database username"),
        "STAR_HERD_POSTGRES_CONNECT_TIMEOUT_SECONDS":
            ask("Connection timeout in seconds", "5"),
        "STAR_HERD_POSTGRES_SSLMODE":
            ask("SSL mode (verify-full/verify-ca/require/disable)"),
        "STAR_HERD_CDS_SCHEMA":
            ask("CDS application schema"),
        "STAR_HERD_CDS_NAMESPACE":
            ask("CDS namespace"),
    }

    sslmode = values["STAR_HERD_POSTGRES_SSLMODE"]

    if sslmode == "disable":
        print("WARNING: PostgreSQL TLS will be disabled.")

        if ask("Type DISABLE to confirm") != "DISABLE":
            raise ValueError("TLS disable not confirmed.")

    else:
        for field, label in (
            ("SSLROOTCERT", "CA certificate path"),
            ("SSLCERT", "Client certificate path"),
            ("SSLKEY", "Client key path"),
        ):
            value = ask(label + " (blank if not applicable)")

            if value:
                values["STAR_HERD_POSTGRES_" + field] = value

    # Fail closed if hidden terminal input is unavailable.
    with warnings.catch_warnings():
        warnings.simplefilter(
            "error", getpass.GetPassWarning
        )

        password = getpass.getpass("Database password: ")

    values["STAR_HERD_POSTGRES_PASSWORD"] = password

    settings = _manual_settings_from_values(values)

    print("Checking read-only CDS connectivity...", flush=True)

    result = check_connection(settings.postgres)

    if result.get("status") != "ok":
        raise ValueError("CDS connectivity check failed.")

    print("[PASS] CDS connectivity verified.")

    _publish_manual_configuration(directory, values)

    print("[PASS] Protected runtime configuration created.")
    print("[PASS] Configuration available to waiting service.")
    print("Runtime configuration location:", directory / "cds.json")

    return 0


def _wait_for_manual_settings(directory):
    directory.mkdir(mode=0o700, exist_ok=True)

    fd = _open_runtime_directory(directory)
    os.close(fd)

    def stop_waiting(signum, frame):
        raise KeyboardInterrupt

    previous_handler = signal.signal(
        signal.SIGTERM, stop_waiting
    )

    last_status = None

    try:
        while True:
            try:
                settings = _read_manual_settings(directory)

                print(json.dumps({
                    "status": "configuration_received",
                    "mode": "manual",
                }), flush=True)

                return settings

            except FileNotFoundError:
                status = "waiting_for_configuration"

            except (OSError, ValueError):
                status = "waiting_for_valid_configuration"

            if status != last_status:
                print(json.dumps({
                    "status": status,
                    "mode": "manual",
                }), flush=True)

                last_status = status

            time.sleep(2)

    finally:
        signal.signal(signal.SIGTERM, previous_handler)


def _runtime_settings(command):
    mode = os.environ.get(
        "STAR_HERD_CDS_STARTUP_MODE", "immediate"
    )

    if mode == "immediate":
        return CdsSettings.from_env()

    if mode != "manual":
        raise ValueError("Unsupported CDS startup mode.")

    directory = _runtime_directory()

    if command in {"serve", "migrate-serve"}:
        return _wait_for_manual_settings(directory)

    # Health checks and explicit administrative commands
    # must never block while waiting for credentials.
    return _read_manual_settings(directory)


def build_service(store, *, initialize=False, mark_stage=None):
    if mark_stage is None:
        mark_stage = lambda stage: None

    mark_stage("runtime_dependencies")
    from .semantic_backend.cds_service import CdsService, load_principals
    from .semantic_backend.config import SemanticBackendSettings
    from .semantic_backend.embeddings import SentenceTransformerEmbeddingProvider
    from .testbed import validate_model

    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", USE_TF="0")
    mark_stage("model_configuration")
    settings = SemanticBackendSettings.from_env()

    mark_stage("model_manifest")
    manifest = validate_model(Path(settings.embedding_model))
    revision = os.environ.get("STAR_HERD_CDS_MODEL_REVISION")
    if not revision or revision != manifest["revision"]:
        raise ValueError("Explicit model revision must match the bundled manifest.")
    mark_stage("service_identities")
    auth_mode = os.environ.get("STAR_HERD_AUTH_MODE", "token")
    principals = load_principals(
        os.environ.get("STAR_HERD_CDS_SERVICES_FILE", ""),
        auth_mode=auth_mode
    )
    if not initialize:
        # Standard serving never initializes the database.
        mark_stage("database_readiness")
        store.ready()

    mark_stage("embedding_preflight")
    identity = manifest["model_id"] + "@" + revision
    embedder = SentenceTransformerEmbeddingProvider(settings.embedding_model,
        local_files_only=True, model_identity=identity)
    vectors = embedder.embed(["STAR-HERD CDS readiness"])
    if len(vectors) != 1 or len(vectors[0]) != manifest["dimensions"]:
        raise ValueError("Bundled model returned unexpected dimensions.")
    mark_stage("service_configuration")
    service = CdsService(
        store, embedder, principals,
        model_revision=revision, settings=settings,
        auth_mode=auth_mode
    )

    if initialize:
        # Validate local configuration, identities and model
        # before any optional schema initialization.
        mark_stage("database_migration")
        store.migrate()
        mark_stage("database_readiness")
        store.ready()

    return service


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
    parser.add_argument("command", choices=["migrate", "check", "serve", "health", "migrate-serve", "provision"])
    parser.add_argument("--host", default=os.environ.get("STAR_HERD_TCP_BIND_ADDRESS", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=os.environ.get("STAR_HERD_TCP_PORT", "8000"))
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be from 1 to 65535")
    stage = "database_configuration"

    def mark_stage(value):
        nonlocal stage
        stage = value

    try:
        if args.command == "provision":
            mark_stage("manual_provisioning")
            return _provision_manual_settings()

        store = CdsStore(_runtime_settings(args.command))
        if args.command == "migrate":
            mark_stage("database_migration")
            store.migrate()
        elif args.command in {"serve", "migrate-serve"}:
            service = build_service(
                store,
                initialize=args.command == "migrate-serve",
                mark_stage=mark_stage,
            )
            mark_stage("tcp_service")
            asyncio.run(serve(service, args.host, args.port))
            return 0
        else:
            mark_stage("database_readiness")
            store.ready()
            if args.command == "health":
                mark_stage("tcp_health")
                with socket.create_connection(("127.0.0.1", args.port), timeout=3):
                    pass
        print(json.dumps({"status": "ok", "action": args.command}))
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        # Never expose exception text, credentials or private settings.
        print(json.dumps({
            "status": "error",
            "action": args.command,
            "stage": stage,
            "message": "CDS action failed; check configuration and readiness.",
        }), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
