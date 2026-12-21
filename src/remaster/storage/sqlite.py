"""SQLite-backed Jobs and durable idempotency keys."""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from importlib.resources import files
import json
from pathlib import Path
import sqlite3
from typing import Any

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


class SQLiteJobStore(SQLProposals):
    def __init__(self, path: str | Path, *, clock: Callable[[], datetime] = utc_now) -> None:
        self._path = path
        self._clock = clock

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self._path, timeout=10)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            with connection:
                if write:
                    connection.execute("BEGIN IMMEDIATE")
                yield connection

    def _proposal_connection(self, *, write: bool):
        return self._connect(write=write)

    def migrate(self) -> None:
        resources = files("remaster.storage").joinpath("migrations")
        with self._connect(write=True) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            migrations = sorted(
                item for item in (resource.name for resource in resources.iterdir())
                if item.endswith(".sql")
            )
            for filename in migrations:
                target = int(filename.split("_", 1)[0])
                if target <= version:
                    continue
                if target != version + 1:
                    raise RuntimeError("SQLite migration sequence has a gap")
                source = resources.joinpath(filename).read_text(encoding="utf-8")
                statement = ""
                for line in source.splitlines(keepends=True):
                    statement += line
                    if sqlite3.complete_statement(statement):
                        connection.execute(statement)
                        statement = ""
                if statement.strip():
                    raise RuntimeError(f"Incomplete SQLite migration: {filename}")
                connection.execute(f"PRAGMA user_version = {target}")
                version = target

    def ping(self) -> bool:
        """Check that the file database and migrated job schema are accessible."""
        try:
            with self._connect() as connection:
                connection.execute("SELECT 1 FROM jobs LIMIT 1").fetchone()
            return True
        except sqlite3.Error:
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
        with self._connect(write=True) as connection:
            now = self._clock().astimezone(UTC)
            connection.execute("DELETE FROM idempotency_keys WHERE expires_at <= ?", (now.isoformat(),))
            existing = connection.execute(
                "SELECT request_body, job_id FROM idempotency_keys WHERE key = ?", (key,)
            ).fetchone()
            if existing is not None:
                if existing["request_body"] != body:
                    raise IdempotencyConflict(existing["job_id"])
                return CreateJobResult(self._get(connection, existing["job_id"]), created=False)

            job = Job()
            connection.execute(
                """INSERT INTO jobs (id, document_id, operation, params, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (job.id, document_id, operation, encode_json(params), job.status,
                 now.isoformat(), now.isoformat()),
            )
            connection.execute(
                "INSERT INTO idempotency_keys (key, request_body, job_id, expires_at) VALUES (?, ?, ?, ?)",
                (key, body, job.id, (now + KEY_LIFETIME).isoformat()),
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
        placeholders = ", ".join("?" for _ in statuses)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT id FROM jobs WHERE status IN ({placeholders}) ORDER BY created_at", statuses
            )
            return [row["id"] for row in rows]

    @staticmethod
    def _get(connection: sqlite3.Connection, job_id: str) -> StoredJob:
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        error = None if row["error_code"] is None else JobError(row["error_code"], row["error_message"])
        result = None if row["result"] is None else json.loads(row["result"])
        return StoredJob(
            Job.restore(row["id"], JobStatus(row["status"]), result, error),
            row["document_id"], row["operation"], json.loads(row["params"]),
            datetime.fromisoformat(row["created_at"]), datetime.fromisoformat(row["updated_at"]),
            row["revision"],
        )

    def save(self, record: StoredJob) -> StoredJob:
        job = record.job
        result = job.result
        error = job.error
        with self._connect(write=True) as connection:
            now = self._clock().astimezone(UTC)
            cursor = connection.execute(
                """UPDATE jobs
                   SET status = ?, result = ?, error_code = ?, error_message = ?,
                       updated_at = ?, revision = revision + 1
                   WHERE id = ? AND revision = ?""",
                (job.status, None if result is None else encode_json(result),
                 None if error is None else error.code, None if error is None else error.message,
                 now.isoformat(), job.id, record.revision),
            )
            if cursor.rowcount == 0:
                raise ConcurrentJobUpdate(job.id)
            return self._get(connection, job.id)
