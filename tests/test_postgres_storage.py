from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import os
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi.testclient import TestClient
import psycopg
from psycopg.rows import dict_row
import pytest

from remaster.api import create_app
from remaster.domain.job import JobError, JobStatus
from remaster.domain.job_store import ConcurrentJobUpdate, IdempotencyConflict
from remaster.storage.postgres import PostgresJobStore
from remaster.storage.sqlite import SQLiteJobStore
from remaster.storage.transfer import transfer_sqlite_to_postgres

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")


def _schema_url(url: str, schema: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    option = f"-csearch_path={schema}"
    query["options"] = f"{query['options']} {option}".strip() if "options" in query else option
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


@pytest.fixture
def database_url():
    schema = f"test_{uuid.uuid4().hex}"
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    try:
        yield _schema_url(TEST_DATABASE_URL, schema)
    finally:
        with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as connection:
            connection.execute(f'DROP SCHEMA "{schema}" CASCADE')


@pytest.fixture
def pg_store(database_url):
    store = PostgresJobStore(database_url)
    store.migrate()
    return store


def create(store, key="request-1", operation="extract_text"):
    body = {"document_id": "doc-1", "operation": operation}
    return store.create(key, body, **body, params={})


def test_migrations_are_applied_once_and_ping_initializes_schema(database_url):
    store = PostgresJobStore(database_url)
    assert store.ping()
    store.migrate()
    with psycopg.connect(database_url, row_factory=dict_row) as connection:
        versions = [row["version"] for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version"
        )]
        tables = {row["table_name"] for row in connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        )}
    assert versions == [1, 2]
    assert {"jobs", "idempotency_keys", "schema_migrations", "proposals", "proposal_decisions"} <= tables


def test_postgres_replay_conflict_expiry_and_lifecycle(database_url):
    time = [datetime(2026, 12, 20, tzinfo=UTC)]
    store = PostgresJobStore(database_url, clock=lambda: time[0])
    store.migrate()

    first = create(store)
    assert first.created
    first.record.job.queue()
    store.save(first.record)

    time[0] += timedelta(hours=23)
    replay = create(store)
    assert not replay.created
    assert replay.record.job.id == first.record.job.id
    assert replay.record.job.status is JobStatus.QUEUED
    with pytest.raises(IdempotencyConflict) as conflict:
        create(store, operation="stats")
    assert conflict.value.job_id == first.record.job.id

    time[0] += timedelta(hours=1)
    replacement = create(store, operation="stats")
    assert replacement.created
    assert replacement.record.job.id != first.record.job.id
    assert store.get(first.record.job.id).job.status is JobStatus.QUEUED

    record = store.get(replacement.record.job.id)
    record.job.queue()
    record = store.save(record)
    record.job.start()
    record = store.save(record)
    record.job.complete({"words": 0})
    store.save(record)

    reopened = PostgresJobStore(database_url)
    stored = reopened.get(replacement.record.job.id)
    assert stored.job.status is JobStatus.PROCESSED
    assert stored.job.result == {"words": 0}
    assert stored.revision == 3
    assert reopened.get("missing") is None


def test_postgres_stale_save_cannot_overwrite_cancellation(pg_store):
    record = create(pg_store).record
    record.job.queue()
    pg_store.save(record)
    worker = pg_store.get(record.job.id)
    cancel = pg_store.get(record.job.id)
    worker.job.start()
    cancel.job.cancel()
    pg_store.save(cancel)
    with pytest.raises(ConcurrentJobUpdate):
        pg_store.save(worker)
    assert pg_store.get(record.job.id).job.status is JobStatus.CANCELLED


def test_postgres_failed_job_persists_error(pg_store):
    record = create(pg_store, key="failed").record
    record.job.queue()
    record = pg_store.save(record)
    record.job.start()
    record = pg_store.save(record)
    record.job.fail(JobError("parse_error", "Bad document"))
    pg_store.save(record)
    stored = pg_store.get(record.job.id)
    assert stored.job.status is JobStatus.FAILED
    assert stored.job.error == JobError("parse_error", "Bad document")
    assert pg_store.ids_in(JobStatus.FAILED) == [record.job.id]
    assert pg_store.ids_in() == []


def test_postgres_concurrent_creates_share_single_job(database_url):
    PostgresJobStore(database_url).migrate()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: create(PostgresJobStore(database_url)), range(8)))
    assert sum(result.created for result in results) == 1
    assert len({result.record.job.id for result in results}) == 1
    with psycopg.connect(database_url) as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1


def test_transfer_copies_sqlite_jobs_and_idempotency_keys(tmp_path, database_url):
    sqlite = SQLiteJobStore(tmp_path / "jobs.sqlite")
    sqlite.migrate()
    created = create(sqlite, key="legacy")
    created.record.job.queue()
    record = sqlite.save(created.record)
    record.job.start()
    record = sqlite.save(record)
    record.job.complete({"text": "перенесено"})
    saved = sqlite.save(record)

    summary = transfer_sqlite_to_postgres(tmp_path / "jobs.sqlite", database_url)
    assert summary == {
        "jobs": 1, "idempotency_keys": 1, "job_ids": [saved.job.id],
    }

    target = PostgresJobStore(database_url)
    transferred = target.get(saved.job.id)
    assert transferred.job.status is JobStatus.PROCESSED
    assert transferred.job.result == {"text": "перенесено"}
    assert transferred.operation == "extract_text"
    assert transferred.revision == saved.revision
    replay = create(target, key="legacy")
    assert not replay.created
    assert replay.record.job.id == saved.job.id


def test_health_endpoints_with_real_postgres_and_unavailable_server(tmp_path, pg_store):
    with TestClient(create_app(tmp_path, store=pg_store)) as client:
        assert client.get("/health/live").json() == {"status": "alive"}
        ready = client.get("/health/ready")
        assert (ready.status_code, ready.json()) == (200, {"status": "ready"})

    unavailable = PostgresJobStore(
        "postgresql://remaster:remaster_dev@127.0.0.1:1/remaster", connect_timeout=1,
    )
    with TestClient(create_app(tmp_path, store=unavailable)) as client:
        live = client.get("/health/live")
        ready = client.get("/health/ready")
        assert (live.status_code, live.json()) == (200, {"status": "alive"})
        assert (ready.status_code, ready.json()) == (503, {"status": "not_ready"})


def test_postgres_proposal_races(pg_store, tmp_path):
    from test_proposals import race
    race(pg_store, tmp_path)


def test_upgrade_existing_translation_and_restart(database_url, tmp_path):
    from importlib.resources import files
    from test_proposals import ACCEPT, seed

    sql = files("remaster.storage").joinpath("migrations_postgres/001_jobs.sql")
    with psycopg.connect(database_url) as db:
        db.execute(sql.read_text(encoding="utf-8"))
        db.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, "
                   "applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)")
        db.execute("INSERT INTO schema_migrations (version) VALUES (1)")
    old = PostgresJobStore(database_url)
    url = seed(old)
    # No lifespan here: exercise the original HTTP reader before startup migrates the DB.
    before = TestClient(create_app(tmp_path, store=old)).get(url).json()
    assert before["result"] == {"text": "bonjour"}
    path = url + "/proposal"
    with TestClient(create_app(tmp_path, store=PostgresJobStore(database_url))) as client:
        assert client.get(url).json() == before
        assert client.get(path).status_code == 404
        proposal = client.post(path).json()
        target = "/proposals/" + proposal["id"] + "/decision"
        saved = client.post(target, json=ACCEPT).json()
        assert saved["decision"]["comment"] == ACCEPT["comment"]
        assert saved["decision"]["decided_at"]
    with TestClient(create_app(tmp_path, store=PostgresJobStore(database_url))) as client:
        assert client.get(url).json() == before
        assert client.get(path).json() == saved
        assert client.post(target, json=ACCEPT).json() == saved
