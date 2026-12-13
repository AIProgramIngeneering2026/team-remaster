import asyncio
from collections import deque
import json

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from remaster.api import create_app
from remaster.translation_client import TranslationClient


def run_job(tmp_path, handler):
    translation = TranslationClient("https://fake-translation.invalid", transport=httpx.MockTransport(handler))
    return run_job_with_client(tmp_path, translation)


def run_job_with_client(tmp_path, translation):
    with TestClient(create_app(tmp_path, translation=translation)) as client:
        document = client.post("/documents", files={"file": ("source.txt", b"hello")}).json()
        created = client.post(
            "/jobs", headers={"Idempotency-Key": "translation"},
            json={"document_id": document["document_id"], "operation": "translate",
                  "params": {"source_lang": "en", "target_lang": "fr"}},
        )
        assert created.status_code == 201
        return client.get(f"/jobs/{created.json()['id']}").json()


def test_translation_with_valid_response_returns_result(tmp_path):
    def provider(request):
        assert request.url.path == "/translate"
        assert request.method == "POST"
        assert json.loads(request.content) == {
            "q": "hello", "source": "en", "target": "fr", "format": "text",
        }
        return httpx.Response(200, json={"translatedText": "bonjour"})

    job = run_job(tmp_path, provider)
    assert job["status"] == "processed"
    assert job["result"] == {"text": "bonjour", "source_lang": "en", "target_lang": "fr"}


@pytest.mark.parametrize("status, media_type", [(200, "text/plain"), (201, "application/json")])
def test_translation_with_wrong_http_contract_rejects_readable_body(tmp_path, status, media_type):
    job = run_job(tmp_path, lambda _: httpx.Response(
        status, headers={"content-type": media_type}, content=b'{"translatedText":"bonjour"}',
    ))
    assert job["status"] == "failed"
    assert job["error"]["code"] == "translation_bad_response"
    assert job["result"] is None


def test_translation_with_blank_translated_text_rejects_provider_payload(tmp_path):
    job = run_job(tmp_path, lambda _: httpx.Response(200, json={"translatedText": " "}))

    assert job["status"] == "failed"
    assert job["error"]["code"] == "translation_bad_response"
    assert job["result"] is None


class FakeTranslationService:
    def __init__(self, *replies):
        self.replies = deque(replies)
        self.calls = 0
        self.app = FastAPI()
        self.app.add_api_route("/translate", self.translate, methods=["POST"])

    async def translate(self):
        self.calls += 1
        status, payload, delay = self.replies.popleft()
        if delay:
            await asyncio.sleep(delay)
        return JSONResponse(payload, status_code=status)

    def client(self, **options):
        return TranslationClient(
            "http://fake-translation", transport=httpx.ASGITransport(app=self.app), **options,
        )


def test_translation_after_transient_failure_retries_and_succeeds(tmp_path):
    fake = FakeTranslationService((503, {}, 0), (200, {"translatedText": "bonjour"}, 0))

    job = run_job_with_client(tmp_path, fake.client())

    assert fake.calls == 2
    assert job["status"] == "processed"
    assert job["result"]["text"] == "bonjour"


def test_translation_after_provider_rejection_does_not_retry(tmp_path):
    fake = FakeTranslationService((400, {"error": "language unavailable"}, 0))

    job = run_job_with_client(tmp_path, fake.client())

    assert fake.calls == 1
    assert job["status"] == "failed"
    assert job["error"]["code"] == "translation_rejected"


def test_translation_with_slow_provider_stops_within_total_budget(tmp_path):
    slow = (200, {"translatedText": "bonjour"}, 3)
    fake = FakeTranslationService(slow, slow, slow)

    job = run_job_with_client(
        tmp_path, fake.client(attempt_timeout=0.25, total_timeout=0.40, max_attempts=3),
    )

    assert fake.calls == 2
    assert job["status"] == "failed"
    assert job["error"]["code"] == "translation_unavailable"
    assert job["error"]["message"] == "Translation time budget exhausted"
    assert job["result"] is None


def test_translation_with_persistent_transient_failure_stops_after_three_attempts(tmp_path):
    reply = (503, {}, 0)
    fake = FakeTranslationService(reply, reply, reply, reply)

    job = run_job_with_client(tmp_path, fake.client())

    assert fake.calls == 3
    assert job["status"] == "failed"
    assert job["error"]["code"] == "translation_unavailable"
