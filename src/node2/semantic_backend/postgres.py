"""Opt-in SELECT-only PostgreSQL connectivity boundary, separate from retrieval."""

from __future__ import annotations

import argparse
import importlib
import ipaddress
import json
import os
import re
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


PREFIX = "STAR_HERD_POSTGRES_"
CHECK_NAME = "postgresql-connectivity"
SSL_MODES = {"disable", "require", "verify-ca", "verify-full"}
# These libpq settings could supply a second target or implicit TLS policy.
# Reject them rather than changing process-global environment for other clients.
LIBPQ_OVERRIDES = {
    "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS", "PGSSLMODE",
    "PGREQUIRESSL", "PGSSLROOTCERT", "PGSSLCERT", "PGSSLKEY", "PGSSLCRL",
    "PGSSLCRLDIR", "PGGSSENCMODE",
}


class PostgresConfigurationError(ValueError):
    code = "postgres_configuration_error"


class PostgresCheckError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _required(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise PostgresConfigurationError(f"{PREFIX}{name} is required and must be non-empty text.")
    return value


def _integer(name: str, value, minimum: int, maximum: int) -> int:
    text = str(value)
    if not re.fullmatch(r"[0-9]+", text) or len(text) > 10:
        raise PostgresConfigurationError(f"{PREFIX}{name} must be an integer from {minimum} to {maximum}.")
    if not minimum <= int(text) <= maximum:
        raise PostgresConfigurationError(f"{PREFIX}{name} must be an integer from {minimum} to {maximum}.")
    return int(text)


def _check_ambient_configuration(environment: Mapping[str, str]) -> None:
    if any(environment.get(name) for name in LIBPQ_OVERRIDES):
        raise PostgresConfigurationError(
            "Ambient libpq routing/TLS overrides are not supported; unset them "
            "and use STAR_HERD_POSTGRES_* settings."
        )


def _password_from_env(environment: Mapping[str, str]) -> str:
    value_key = PREFIX + "PASSWORD"
    file_key = PREFIX + "PASSWORD_FILE"

    if value_key in environment and file_key in environment:
        raise PostgresConfigurationError(
            "Select exactly one PostgreSQL password source."
        )

    if file_key not in environment:
        return _required(
            "PASSWORD", environment.get(value_key, "")
        )

    try:
        path = Path(
            _required("PASSWORD_FILE", environment[file_key])
        )

        if not path.is_file():
            raise ValueError

        with path.open("rb") as stream:
            raw = stream.read(4097)

        if len(raw) > 4096:
            raise ValueError

        return _required("PASSWORD", raw.decode("utf-8"))

    except (OSError, UnicodeError, ValueError):
        raise PostgresConfigurationError(
            "PostgreSQL password file must be a readable, "
            "non-empty UTF-8 file (maximum 4096 bytes)."
        ) from None


@dataclass(frozen=True)
class PostgresSettings:
    host: str
    port: int
    database: str
    user: str
    password: str = field(repr=False)
    connect_timeout_seconds: int
    sslmode: str
    sslrootcert: str | None = None
    sslcert: str | None = None
    sslkey: str | None = field(default=None, repr=False)

    def __post_init__(self):
        host = _required("HOST", self.host)
        try:
            ipaddress.ip_address(host)
        except ValueError:
            labels = host.rstrip(".").split(".")
            if len(host) > 253 or not all(
                re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                for label in labels
            ):
                raise PostgresConfigurationError(
                    f"{PREFIX}HOST must be one DNS hostname or IP address, without a URL, port or host list."
                ) from None
        object.__setattr__(self, "port", _integer("PORT", self.port, 1, 65535))
        object.__setattr__(self, "connect_timeout_seconds", _integer(
            "CONNECT_TIMEOUT_SECONDS", self.connect_timeout_seconds, 2, 60
        ))
        for name, value in (("DATABASE", self.database), ("USER", self.user), ("PASSWORD", self.password)):
            _required(name, value)
        if "=" in self.database or self.database.startswith(("postgres:", "postgresql:")):
            raise PostgresConfigurationError(f"{PREFIX}DATABASE must be a database name, not a connection string.")
        if self.sslmode not in SSL_MODES:
            raise PostgresConfigurationError(
                f"{PREFIX}SSLMODE is required: disable, require, verify-ca or verify-full."
            )
        if self.sslmode in {"verify-ca", "verify-full"} and not self.sslrootcert:
            raise PostgresConfigurationError(f"{PREFIX}SSLROOTCERT is required for certificate verification.")
        if bool(self.sslcert) != bool(self.sslkey):
            raise PostgresConfigurationError(f"{PREFIX}SSLCERT and {PREFIX}SSLKEY must be supplied together.")
        for name, value in (("SSLROOTCERT", self.sslrootcert), ("SSLCERT", self.sslcert), ("SSLKEY", self.sslkey)):
            if value is not None:
                try:
                    valid = isinstance(value, str) and bool(value.strip()) and Path(value).is_file()
                except (OSError, ValueError):
                    valid = False
                if not valid:
                    raise PostgresConfigurationError(f"{PREFIX}{name} must name an existing file.")
                if self.sslmode == "disable":
                    raise PostgresConfigurationError(f"{PREFIX}{name} cannot be used with SSLMODE=disable.")

    @classmethod
    def from_env(cls, environment: Mapping[str, str] | None = None) -> PostgresSettings | None:
        environment = os.environ if environment is None else environment
        enabled = environment.get(f"{PREFIX}ENABLED", "false").strip().lower()
        if enabled in {"false", "0"}:
            return None
        if enabled not in {"true", "1"}:
            raise PostgresConfigurationError(f"{PREFIX}ENABLED must be true/1 or false/0.")
        _check_ambient_configuration(environment)
        return cls(
            host=environment.get(f"{PREFIX}HOST", ""),
            port=environment.get(f"{PREFIX}PORT", ""),
            database=environment.get(f"{PREFIX}DATABASE", ""),
            user=environment.get(f"{PREFIX}USER", ""),
            password=_password_from_env(environment),
            connect_timeout_seconds=environment.get(f"{PREFIX}CONNECT_TIMEOUT_SECONDS", ""),
            sslmode=environment.get(f"{PREFIX}SSLMODE", ""),
            sslrootcert=environment.get(f"{PREFIX}SSLROOTCERT") or None,
            sslcert=environment.get(f"{PREFIX}SSLCERT") or None,
            sslkey=environment.get(f"{PREFIX}SSLKEY") or None,
        )

    def connection_kwargs(self) -> dict:
        # Data stays in driver keyword arguments; no hand-built credential DSN.
        arguments = {
            "host": self.host, "port": self.port, "dbname": self.database,
            "user": self.user, "password": self.password,
            "connect_timeout": self.connect_timeout_seconds, "sslmode": self.sslmode,
            "gssencmode": "disable",  # The explicit SSL mode controls this probe's transport.
            "application_name": "star-herd-postgres-probe",
            "options": "-c default_transaction_read_only=on -c search_path=pg_catalog "
                       f"-c statement_timeout={self.connect_timeout_seconds * 1000}",
        }
        for name in ("sslrootcert", "sslcert", "sslkey"):
            if getattr(self, name) is not None:
                arguments[name] = getattr(self, name)
        return arguments


def _load_driver():
    try:
        return importlib.import_module("psycopg")
    except ImportError:
        raise PostgresCheckError(
            "postgres_driver_missing", "Install apps/backend/requirements-postgres.txt to enable PostgreSQL checks."
        ) from None


def check_connection(settings: PostgresSettings) -> dict:
    """One connection, one fixed SELECT, no retry or change to retrieval storage."""
    _check_ambient_configuration(os.environ)
    driver = _load_driver()
    connected = False
    try:
        with closing(driver.connect(**settings.connection_kwargs(), autocommit=True)) as connection:
            connected = True
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                row = cursor.fetchone()
            if row != (1,):
                raise PostgresCheckError("postgres_check_failed", "PostgreSQL connectivity probe returned an unexpected result.")
            return {
                "status": "ok", "check": CHECK_NAME, "value": row[0],
                "server_version": connection.info.server_version,
                "tls": bool(connection.pgconn.ssl_in_use),
            }
    except driver.Error as error:
        # Driver diagnostics may contain passwords/DSNs or endpoint details.
        # Inspect only to classify, then replace them with fixed public messages.
        text = str(error).lower()
        if connected:
            code, message = "postgres_check_failed", "PostgreSQL read-only connectivity probe failed."
        elif getattr(error, "sqlstate", None) in {"28P01", "28000"} or "authentication failed" in text:
            code, message = "postgres_authentication_failed", "PostgreSQL authentication failed."
        elif "timeout" in text or "timed out" in text:
            code, message = "postgres_timeout", "PostgreSQL connection timed out."
        elif any(word in text for word in ("ssl", "tls", "certificate")):
            code, message = "postgres_tls_error", "PostgreSQL TLS connection failed; configured SSL mode was not changed."
        else:
            code, message = "postgres_unavailable", "PostgreSQL connection failed."
        raise PostgresCheckError(code, message) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Opt-in, SELECT-only PostgreSQL connectivity check.")
    parser.parse_args(argv)
    try:
        settings = PostgresSettings.from_env()
        result = check_connection(settings) if settings else {"status": "disabled", "check": CHECK_NAME}
    except (PostgresConfigurationError, PostgresCheckError) as error:
        print(json.dumps({"status": "error", "check": CHECK_NAME,
                          "error": {"code": error.code, "message": str(error)}}))
        return 2 if isinstance(error, PostgresConfigurationError) else 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
