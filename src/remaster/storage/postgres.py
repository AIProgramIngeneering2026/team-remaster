"""PostgreSQL-backed Jobs and durable idempotency keys."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.resources import files
import json
from threading import Lock
from typing import Any

import psycopg
from psycopg.rows import dict_row

from remaster.storage.proposals import SQLProposals
from remaster.domain.job import Job, JobError, JobStatus
from remaster.domain.job_store import (
    KEY_LIFETIME,
    ConcurrentJobUpdate,
    CreateJobResult,
    IdempotencyConflict,
    StoredJob,
    encode_json,
    utc_now,
)


class StorageUnavailable(Exception):
    """The PostgreSQL server cannot be reached right now."""


def _as_utc(value: datetime | str) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return parsed.astimezone(UTC)


def _split_statements(source: str) -> list[str]:
    return [part.strip() for part in source.split(";") if part.strip()]


class PostgresJobStore(SQLProposals):
    """JobStore implementation using PostgreSQL and numbered SQL migrations."""

    def __init__(
        self, database_url: str, *, clock: Callable[[], datetime] = utc_now,
        connect_timeout: int = 2,
    ) -> None:
        self._database_url = database_url
        self._clock = clock
        self._connect_timeout = connect_timeout
        self._migrated = False
        self._migration_lock = Lock()

    @contextmanager
    def _connect(self) -> Iterator[psycopg.Connection]:
        try:
            connection = psycopg.connect(
                self._database_url,
                row_factory=dict_row,
                connect_timeout=self._connect_timeout,
            )
        except psycopg.OperationalError as error:
            raise StorageUnavailable("PostgreSQL is unavailable") from error
        try:
            with connection:
                yield connection
        except psycopg.OperationalError as error:
            raise StorageUnavailable("PostgreSQL is unavailable") from error
        finally:
            connection.close()

    _param = "%s"

    def _proposal_connection(self, *, write: bool):
        return self._connect()

    def migrate(self) -> None:
        resources = files("remaster.storage").joinpath("migrations_postgres")
        with self._migration_lock:
            with self._connect() as connection:
                connection.execute("SELECT pg_advisory_xact_lock(74001)")
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS schema_migrations (
                           version INTEGER PRIMARY KEY,
                           applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                       )"""
                )
                applied = {
                    row["version"]
                    for row in connection.execute("SELECT version FROM schema_migrations").fetchall()
                }
                migrations = sorted(
                    (item for item in resources.iterdir() if item.name.endswith(".sql")),
                    key=lambda item: int(item.name.split("_", 1)[0]),
                )
                for migration in migrations:
                    version = int(migration.name.split("_", 1)[0])
                    if version in applied:
                        continue
                    for statement in _split_statements(migration.read_text(encoding="utf-8")):
                        connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s)", (version,)
                    )
                    applied.add(version)
            self._migrated = True

    def ping(self) -> bool:
        """Readiness probe: database reachable and job schema migrated."""
        try:
            if not self._migrated:
                self.migrate()
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
            return True
        except (StorageUnavailable, psycopg.Error, OSError):
            return False

    def create(
        self,
        key: str,
        request_body: dict[str, Any],
        *,
        document_id: str,
        operation: str,
        params: dict[str, Any],
    ) -> CreateJobResult:
        body = encode_json(request_body)
        with self._connect() as connection:
            now = self._clock().astimezone(UTC)
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
            connection.execute("DELETE FROM idempotency_keys WHERE expires_at <= %s", (now,))
            existing = connection.execute(
                "SELECT request_body, job_id FROM idempotency_keys WHERE key = %s", (key,)
            ).fetchone()
            if existing is not None:
                if existing["request_body"] != body:
                    raise IdempotencyConflict(existing["job_id"])
                return CreateJobResult(self._get(connection, existing["job_id"]), created=False)

            job = Job()
            connection.execute(
                """INSERT INTO jobs (id, document_id, operation, params, status, created_at, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (job.id, document_id, operation, encode_json(params), job.status,
                 now, now),
            )
            connection.execute(
                """INSERT INTO idempotency_keys (key, request_body, job_id, expires_at)
                   VALUES (%s, %s, %s, %s)""",
                (key, body, job.id, now + KEY_LIFETIME),
            )
            return CreateJobResult(self._get(connection, job.id), created=True)

    def get(self, job_id: str) -> StoredJob | None:
        with self._connect() as connection:
            try:
                return self._get(connection, job_id)
            except KeyError:
                return None

    def ids_in(self, *statuses: JobStatus) -> list[str]:
        if not statuses:
            return []
        placeholders = ", ".join("%s" for _ in statuses)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT id FROM jobs WHERE status IN ({placeholders}) ORDER BY created_at",
                tuple(status.value for status in statuses),
            ).fetchall()
            return [row["id"] for row in rows]

    @staticmethod
    def _get(connection: psycopg.Connection, job_id: str) -> StoredJob:
        row = connection.execute("SELECT * FROM jobs WHERE id = %s", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        error = None if row["error_code"] is None else JobError(row["error_code"], row["error_message"])
        result = None if row["result"] is None else json.loads(row["result"])
        return StoredJob(
            Job.restore(row["id"], JobStatus(row["status"]), result, error),
            row["document_id"], row["operation"], json.loads(row["params"]),
            _as_utc(row["created_at"]), _as_utc(row["updated_at"]), row["revision"],
        )

    def save(self, record: StoredJob) -> StoredJob:
        job = record.job
        result = job.result
        error = job.error
        with self._connect() as connection:
            now = self._clock().astimezone(UTC)
            cursor = connection.execute(
                """UPDATE jobs
                   SET status = %s, result = %s, error_code = %s, error_message = %s,
                       updated_at = %s, revision = revision + 1
                   WHERE id = %s AND revision = %s""",
                (job.status.value, None if result is None else encode_json(result),
                 None if error is None else error.code, None if error is None else error.message,
                 now, job.id, record.revision),
            )
            if cursor.rowcount == 0:
                raise ConcurrentJobUpdate(job.id)
            return self._get(connection, job.id)
