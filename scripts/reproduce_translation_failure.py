"""Reproduce an external translation timeout and print safe structured events."""

import asyncio
import io
import json
import logging
from pathlib import Path
import tempfile

from fastapi.testclient import TestClient
import httpx

from remaster.api import create_app
from remaster.events import EVENTS_LOGGER_NAME
from remaster.translation_client import TranslationClient


class SlowTranslationTransport(httpx.AsyncBaseTransport):
    """Accept the request and answer later than the client timeout."""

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


def main() -> int:
    events_logger = logging.getLogger(EVENTS_LOGGER_NAME)
    for handler in events_logger.handlers:
        if getattr(handler, "_remaster_events", False) and hasattr(handler, "setStream"):
            handler.setStream(io.StringIO())
    recorder = RecordingHandler()
    events_logger.addHandler(recorder)

    transport = SlowTranslationTransport()
    translation = TranslationClient(
        "http://fake-translation.invalid", transport=transport,
        attempt_timeout=0.05, total_timeout=0.12, max_attempts=3,
    )
    with tempfile.TemporaryDirectory() as directory:
        with TestClient(create_app(Path(directory), translation=translation)) as client:
            document = client.post(
                "/documents", files={"file": ("failure-demo.txt", b"timeout demo document")},
            )
            created = client.post(
                "/jobs",
                headers={"Idempotency-Key": "p7-timeout-demo"},
                json={
                    "document_id": document.json()["document_id"],
                    "operation": "translate",
                    "params": {"target_lang": "fr"},
                },
            )
            job_id = created.json()["id"]
            job = client.get(f"/jobs/{job_id}").json()

    safe_fields = (
        "time", "level", "event", "correlation_id", "job_id", "operation",
        "outcome", "error_code", "method", "path", "status_code",
    )
    safe_events = [
        {key: event[key] for key in safe_fields if key in event}
        for event in recorder.events
        if event.get("job_id") == job_id
    ]
    print(json.dumps({
        "fake_transport_requests": transport.requests,
        "job": {
            "id": job["id"],
            "status": job["status"],
            "error": job["error"],
            "result": job["result"],
        },
        "events": safe_events,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
