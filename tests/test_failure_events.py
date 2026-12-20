import asyncio
import json
import logging

from fastapi.testclient import TestClient
import httpx

from remaster.api import create_app
from remaster.events import EVENTS_LOGGER_NAME
from remaster.translation_client import TranslationClient


class SlowTranslationTransport(httpx.AsyncBaseTransport):
    """Accepts the request, then answers later than the configured timeout."""

    def __init__(self, delay: float = 1.0) -> None:
        self.delay = delay
        self.requests = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        await asyncio.sleep(self.delay)
        return httpx.Response(200, json={"translatedText": "too late"})


class RecordingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.events.append(json.loads(record.getMessage()))


def test_translation_timeout_failure_events_and_job_outcome(tmp_path):
    secret_content = "timeout demo document content"
    handler = RecordingHandler()
    events_logger = logging.getLogger(EVENTS_LOGGER_NAME)
    events_logger.addHandler(handler)
    transport = SlowTranslationTransport()
    translation = TranslationClient(
        "http://fake-translation.invalid", transport=transport,
        attempt_timeout=0.05, total_timeout=0.12, max_attempts=3,
    )
    try:
        with TestClient(create_app(tmp_path, translation=translation)) as client:
            document = client.post(
                "/documents", files={"file": ("failure-demo.txt", secret_content.encode("utf-8"))},
            )
            assert document.status_code == 201
            created = client.post(
                "/jobs",
                headers={"Idempotency-Key": "p7-timeout-demo"},
                json={
                    "document_id": document.json()["document_id"],
                    "operation": "translate",
                    "params": {"target_lang": "fr"},
                },
            )
            assert created.status_code == 201
            job_id = created.json()["id"]
            create_correlation_id = created.headers["x-correlation-id"]
            job = client.get(f"/jobs/{job_id}").json()
    finally:
        events_logger.removeHandler(handler)

    assert transport.requests >= 1
    assert job["status"] == "failed"
    assert job["error"]["code"] == "translation_unavailable"
    assert job["result"] is None

    started = [e for e in handler.events if e["event"] == "job.started" and e["job_id"] == job_id]
    finished = [e for e in handler.events if e["event"] == "job.finished" and e["job_id"] == job_id]
    assert len(started) == 1
    assert len(finished) == 1
    assert started[0]["correlation_id"] == create_correlation_id
    assert started[0]["operation"] == "translate"
    assert started[0]["outcome"] == "processing"
    assert finished[0]["correlation_id"] == create_correlation_id
    assert finished[0]["operation"] == "translate"
    assert finished[0]["outcome"] == "failed"
    assert finished[0]["error_code"] == "translation_unavailable"

    serialized = json.dumps(handler.events, ensure_ascii=False)
    assert secret_content not in serialized

    safe_fields = (
        "time", "level", "event", "correlation_id", "job_id", "operation",
        "outcome", "error_code", "method", "path", "status_code",
    )
    safe_events = [
        {key: event[key] for key in safe_fields if key in event}
        for event in handler.events
        if event.get("job_id") == job_id
    ]
    fragment = {
        "fake_transport_requests": transport.requests,
        "job": {
            "id": job["id"],
            "status": job["status"],
            "error": job["error"],
            "result": job["result"],
        },
        "events": safe_events,
    }
    print(json.dumps(fragment, ensure_ascii=False, indent=2))
