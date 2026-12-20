"""Copy Jobs and idempotency keys from the legacy SQLite database to PostgreSQL."""

import argparse
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

import psycopg

from remaster.storage.postgres import PostgresJobStore


def _as_utc(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)


def transfer_sqlite_to_postgres(
    sqlite_path: str | Path, database_url: str, *, job_id: str | None = None,
) -> dict[str, Any]:
    """Upsert jobs and their idempotency keys into an already reachable PostgreSQL."""
    source = sqlite3.connect(str(sqlite_path))
    source.row_factory = sqlite3.Row
    try:
        if job_id is None:
            jobs = [dict(row) for row in source.execute("SELECT * FROM jobs ORDER BY created_at")]
            keys = [dict(row) for row in source.execute("SELECT * FROM idempotency_keys ORDER BY key")]
        else:
            jobs = [dict(row) for row in source.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))]
            keys = [dict(row) for row in source.execute(
                "SELECT * FROM idempotency_keys WHERE job_id = ? ORDER BY key", (job_id,)
            )]
    finally:
        source.close()

    PostgresJobStore(database_url).migrate()
    with psycopg.connect(database_url) as connection:
        for row in jobs:
            connection.execute(
                """INSERT INTO jobs (id, document_id, operation, params, status, result,
                                      error_code, error_message, created_at, updated_at, revision)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET
                       document_id = EXCLUDED.document_id,
                       operation = EXCLUDED.operation,
                       params = EXCLUDED.params,
                       status = EXCLUDED.status,
                       result = EXCLUDED.result,
                       error_code = EXCLUDED.error_code,
                       error_message = EXCLUDED.error_message,
                       created_at = EXCLUDED.created_at,
                       updated_at = EXCLUDED.updated_at,
                       revision = EXCLUDED.revision""",
                (row["id"], row["document_id"], row["operation"], row["params"], row["status"],
                 row["result"], row["error_code"], row["error_message"],
                 _as_utc(row["created_at"]), _as_utc(row["updated_at"]), row["revision"]),
            )
        for row in keys:
            connection.execute(
                """INSERT INTO idempotency_keys (key, request_body, job_id, expires_at)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (key) DO UPDATE SET
                       request_body = EXCLUDED.request_body,
                       job_id = EXCLUDED.job_id,
                       expires_at = EXCLUDED.expires_at""",
                (row["key"], row["request_body"], row["job_id"], _as_utc(row["expires_at"])),
            )
    return {
        "jobs": len(jobs),
        "idempotency_keys": len(keys),
        "job_ids": [row["id"] for row in jobs],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Transfer Jobs and idempotency keys from SQLite to PostgreSQL.",
    )
    parser.add_argument("--sqlite", default=".remaster-data/jobs.sqlite", help="Path to the SQLite file")
    parser.add_argument(
        "--target", default=os.environ.get("DATABASE_URL", ""),
        help="PostgreSQL URL (defaults to DATABASE_URL)",
    )
    parser.add_argument("--job-id", help="Transfer only one Job")
    args = parser.parse_args(argv)
    if not args.target:
        parser.error("Provide --target or DATABASE_URL")
    summary = transfer_sqlite_to_postgres(args.sqlite, args.target, job_id=args.job_id)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
