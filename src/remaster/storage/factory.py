"""Select the JobStore implementation from a DATABASE_URL value."""

from pathlib import Path

from remaster.domain.job_store import JobStore
from remaster.storage.postgres import PostgresJobStore
from remaster.storage.sqlite import SQLiteJobStore


def store_from_database_url(url: str) -> JobStore:
    scheme = url.split(":", 1)[0].lower()
    if scheme in {"postgresql", "postgres"}:
        return PostgresJobStore(url)
    if scheme == "sqlite":
        if url.startswith("sqlite:////"):
            path = "/" + url[len("sqlite:////"):]
        elif url.startswith("sqlite:///"):
            path = url[len("sqlite:///"):]
        else:
            raise ValueError("SQLite DATABASE_URL must use sqlite:///path or sqlite:////absolute-path")
        if not path or path == ":memory:":
            raise ValueError("SQLite DATABASE_URL must point to a file")
        return SQLiteJobStore(Path(path))
    raise ValueError(f"Unsupported DATABASE_URL scheme: {scheme}")
