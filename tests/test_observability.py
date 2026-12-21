from contextlib import contextmanager
from datetime import datetime
import json
import logging
from uuid import uuid4

from fastapi.testclient import TestClient

from remaster.api import create_app
from remaster.events import EVENTS_LOGGER_NAME
from remaster.storage.sqlite import SQLiteJobStore
from remaster.translation_client import TranslationError


class RecordingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.events.append(json.loads(record.getMessage()))


@contextmanager
def recorded_events():
    handler = RecordingHandler()
    logger = logging.getLogger(EVENTS_LOGGER_NAME)
    logger.addHandler(handler)
    try:
        yield handler.events
    finally:
        logger.removeHandler(handler)


def upload(client, content: bytes = b"hello world", filename: str = "test.txt") -> str:
    response = client.post("/documents", files={"file": (filename, content)})
    assert response.status_code == 201
    return response.json()["document_id"]


def submit(client, document_id: str, *, operation: str = "extract_text",
           params: dict | None = None, key: str = "event-key"):
    return client.post(
        "/jobs",
        headers={"Idempotency-Key": key},
        json={"document_id": document_id, "operation": operation, "params": params or {}},
    )


class UnavailableTranslationClient:
    def translate(self, text: str, source: str, target: str) -> str:
        raise TranslationError("translation_unavailable", "Translation service unavailable after retries")


def test_job_events_cover_successful_job(tmp_path):
    with recorded_events() as events:
        with TestClient(create_app(tmp_path)) as client:
            created = submit(client, upload(client), key="success")
            assert created.status_code == 201
            job_id = created.json()["id"]
            assert client.get(f"/jobs/{job_id}").json()["status"] == "processed"

    started = [event for event in events if event["event"] == "job.started" and event["job_id"] == job_id]
    finished = [event for event in events if event["event"] == "job.finished" and event["job_id"] == job_id]
    assert len(started) == 1
    assert len(finished) == 1
    for event in (started[0], finished[0]):
        assert {"time", "level", "event", "job_id", "operation", "outcome"} <= event.keys()
        assert datetime.fromisoformat(event["time"]).tzinfo is not None
        assert event["level"] == "INFO"
        assert event["job_id"] == job_id
        assert event["operation"] == "extract_text"
    assert started[0]["outcome"] == "processing"
    assert finished[0]["outcome"] == "processed"
    assert "error_code" not in finished[0]


def test_job_events_cover_failed_job_with_error_code(tmp_path):
    with recorded_events() as events:
        with TestClient(create_app(tmp_path, translation=UnavailableTranslationClient())) as client:
            created = submit(
                client, upload(client), operation="translate",
                params={"target_lang": "fr"}, key="failure",
            )
            assert created.status_code == 201
            job_id = created.json()["id"]
            job = client.get(f"/jobs/{job_id}").json()

    assert job["status"] == "failed"
    assert job["error"]["code"] == "translation_unavailable"
    started = [event for event in events if event["event"] == "job.started" and event["job_id"] == job_id]
    finished = [event for event in events if event["event"] == "job.finished" and event["job_id"] == job_id]
    assert len(started) == 1
    assert len(finished) == 1
    assert started[0]["operation"] == "translate"
    assert started[0]["outcome"] == "processing"
    assert finished[0]["operation"] == "translate"
    assert finished[0]["outcome"] == "failed"
    assert finished[0]["error_code"] == "translation_unavailable"


def test_correlation_ids_link_creation_background_and_status_without_secrets(tmp_path):
    secret = "SUPER-SECRET-DOCUMENT-CONTENT-5c1d"
    with recorded_events() as events:
        with TestClient(create_app(tmp_path)) as client:
            uploaded = client.post(
                "/documents",
                files={"file": ("secret.txt", secret.encode("utf-8"))},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert uploaded.status_code == 201
            document_id = uploaded.json()["document_id"]

            created = client.post(
                "/jobs",
                headers={"Idempotency-Key": "secret-key", "X-Correlation-ID": "fixed-client-id"},
                json={"document_id": document_id, "operation": "extract_text"},
            )
            assert created.status_code == 201
            job_id = created.json()["id"]
            create_cid = created.headers["x-correlation-id"]
            assert create_cid != "fixed-client-id"

            first_status = client.get(f"/jobs/{job_id}")
            second_status = client.get(f"/jobs/{job_id}")
            assert first_status.status_code == 200
            assert second_status.status_code == 200
            status_cid = first_status.headers["x-correlation-id"]
            second_cid = second_status.headers["x-correlation-id"]

    assert len({create_cid, status_cid, second_cid}) == 3
    serialized = "\n".join(json.dumps(event, ensure_ascii=False) for event in events)
    assert secret not in serialized

    create_request = next(
        event for event in events
        if event["event"] == "http.request" and event["method"] == "POST" and event["path"] == "/jobs"
    )
    assert create_request["correlation_id"] == create_cid
    assert create_request["job_id"] == job_id

    created_event = next(event for event in events if event["event"] == "job.created")
    assert created_event["correlation_id"] == create_cid
    assert created_event["job_id"] == job_id

    background = [
        event for event in events
        if event["event"] in {"job.started", "job.finished"} and event["job_id"] == job_id
    ]
    assert [event["event"] for event in background] == ["job.started", "job.finished"]
    assert all(event["correlation_id"] == create_cid for event in background)
    assert all(event["job_id"] == job_id for event in background)

    status_records = [event for event in events if event.get("correlation_id") == status_cid]
    assert status_records
    assert all(event.get("job_id") == job_id for event in status_records)
    assert sum(event["event"] == "job.status" for event in status_records) == 1

    second_records = [event for event in events if event.get("correlation_id") == second_cid]
    assert second_records
    assert all(event.get("job_id") == job_id for event in second_records)

    request_logs = [event for event in events if event["event"] == "http.request"]
    correlation_ids = [event["correlation_id"] for event in request_logs]
    assert len(correlation_ids) == len(set(correlation_ids))


def test_unexpected_error_event_does_not_expose_exception_message(tmp_path, monkeypatch):
    secret = "SECRET-EXCEPTION-DETAIL-9f3b"

    def broken(self, job_id):
        raise RuntimeError(f"failed while reading {secret}")

    monkeypatch.setattr(SQLiteJobStore, "get", broken)
    with recorded_events() as events:
        with TestClient(create_app(tmp_path), raise_server_exceptions=False) as client:
            response = client.get(f"/jobs/{uuid4()}")

    assert response.status_code == 500
    assert response.json()["code"] == "internal_error"
    serialized = "\n".join(json.dumps(event, ensure_ascii=False) for event in events)
    assert secret not in serialized
    failed = [event for event in events if event["event"] == "request.failed"]
    assert len(failed) == 1
    assert failed[0]["error_type"] == "RuntimeError"
    assert "error_message" not in failed[0]
    assert "traceback" not in failed[0]


def test_proposal_correlation_and_denial(tmp_path):
    from remaster.advisor import MockAdvisor
    from test_proposals import seed

    class InvalidOnce(MockAdvisor):
        invalid = True

        async def run(self, context):
            result = await super().run(context)
            if self.invalid:
                self.invalid = False
                result["decision"] = "private-instruction"
            return result

    store = SQLiteJobStore(tmp_path / "journal.db")
    with recorded_events() as events, TestClient(
        create_app(tmp_path, store=store, advisor=InvalidOnce())
    ) as client:
        path = seed(store) + "/proposal"
        assert client.post(path).status_code == 502
        proposal = client.post(path).json()
        response = client.post("/proposals/" + proposal["id"] + "/decision",
                               json={"choice": "accepted", "comment": "private-comment"})
        assert response.status_code == 200
    denied, ready, decision = [e for e in events if e["event"].startswith("proposal.")]
    assert denied["reason"] == "invalid_advice"
    assert ready["job_id"] == decision["job_id"] == denied["job_id"] == proposal["job_id"]
    assert ready["proposal_id"] == decision["proposal_id"] == proposal["id"]
    assert ready["correlation_id"] != decision["correlation_id"]
    assert "private-" not in json.dumps(events)
    assert "bonjour" not in json.dumps(events)
