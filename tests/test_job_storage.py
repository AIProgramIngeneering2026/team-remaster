from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
import sqlite3

import pytest

from remaster.domain.job import JobError, JobStatus
from remaster.domain.job_store import ConcurrentJobUpdate, IdempotencyConflict
from remaster.storage.memory import MemoryJobStore
from remaster.storage.sqlite import SQLiteJobStore


def create(store, key="request-1", operation="extract_text"):
    body = {"document_id": "doc-1", "operation": operation}
    return store.create(key, body, **body, params={})


@pytest.fixture(params=["memory", "sqlite"])
def store_and_clock(request, tmp_path):
    time = [datetime(2026, 11, 29, tzinfo=UTC)]
    if request.param == "memory":
        return MemoryJobStore(clock=lambda: time[0]), time
    store = SQLiteJobStore(tmp_path / "jobs.sqlite", clock=lambda: time[0])
    store.migrate()
    return store, time


def test_replay_returns_current_job_and_expires_after_24_hours(store_and_clock):
    store, time = store_and_clock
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


def test_stale_save_cannot_overwrite_cancellation(store_and_clock):
    store, _ = store_and_clock
    record = create(store).record
    record.job.queue()
    store.save(record)
    worker = store.get(record.job.id)
    cancel = store.get(record.job.id)
    worker.job.start()
    cancel.job.cancel()
    store.save(cancel)
    with pytest.raises(ConcurrentJobUpdate):
        store.save(worker)
    assert store.get(record.job.id).job.status is JobStatus.CANCELLED


def test_migrations_and_result_survive_reopening(tmp_path):
    path = tmp_path / "jobs.sqlite"
    store = SQLiteJobStore(path)
    store.migrate()
    record = create(store).record
    record.job.queue()
    record = store.save(record)
    record.job.start()
    record = store.save(record)
    record.job.complete({"text": "Готово"})
    store.save(record)
    rejected = create(store, key="request-2").record
    rejected.job.reject(JobError("unsupported_format", "Unsupported format"))
    store.save(rejected)

    reopened = SQLiteJobStore(path)
    reopened.migrate()
    replay = create(reopened)
    assert not replay.created
    assert replay.record.job.status is JobStatus.PROCESSED
    assert replay.record.job.result == {"text": "Готово"}
    assert replay.record.document_id == "doc-1"
    assert replay.record.created_at == record.created_at
    assert reopened.get(rejected.job.id).job.error == rejected.job.error
    assert reopened.get("missing") is None


def test_concurrent_creates_share_single_job(tmp_path):
    path = tmp_path / "jobs.sqlite"
    SQLiteJobStore(path).migrate()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: create(SQLiteJobStore(path)), range(8)))
    assert sum(result.created for result in results) == 1
    assert len({result.record.job.id for result in results}) == 1
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone() == (1,)


def test_failed_key_write_does_not_leave_a_job(tmp_path):
    path = tmp_path / "jobs.sqlite"
    store = SQLiteJobStore(path)
    store.migrate()
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("""
            CREATE TRIGGER fail_key AFTER INSERT ON idempotency_keys
            BEGIN
                SELECT RAISE(FAIL, 'key write failed');
            END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="key write failed"):
        create(store)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM jobs").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM idempotency_keys").fetchone() == (0,)


def test_failed_result_write_leaves_job_processing(tmp_path):
    path = tmp_path / "jobs.sqlite"
    store = SQLiteJobStore(path)
    store.migrate()
    record = create(store).record
    record.job.queue()
    record = store.save(record)
    record.job.start()
    record = store.save(record)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("""
            CREATE TRIGGER fail_outcome AFTER UPDATE OF result ON jobs
            WHEN NEW.result IS NOT NULL
            BEGIN
                SELECT RAISE(FAIL, 'result write failed');
            END
        """)
    record.job.complete({"text": "Готово"})
    with pytest.raises(sqlite3.IntegrityError, match="result write failed"):
        store.save(record)
    current = store.get(record.job.id)
    assert current.job.status is JobStatus.PROCESSING
    assert current.job.result is None
    assert current.revision == record.revision
