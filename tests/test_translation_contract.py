import json

import httpx
from fastapi.testclient import TestClient
import pytest

from remaster.api import create_app
from remaster.translation_client import TranslationClient


def run_job(tmp_path, handler):
    translation = TranslationClient("https://fake-translation.invalid", transport=httpx.MockTransport(handler))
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
