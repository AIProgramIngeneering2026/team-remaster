from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import yaml

from remaster.api import MAX_FILE_BYTES, MAX_JOB_BYTES, create_app
from remaster.processors.text_extractor import TextExtractor
from remaster.storage.sqlite import SQLiteJobStore


def upload(client, filename="test.txt"):
    response = client.post("/documents", files={"file": (filename, b"hello world")})
    assert response.status_code == 201
    return response.json()["document_id"]


def submit(client, document_id, *, operation="extract_text", key="one", **fields):
    return client.post("/jobs", headers={"Idempotency-Key": key}, json={
        "document_id": document_id, "operation": operation, **fields,
    })


def assert_error(response, status, code):
    assert response.status_code == status
    assert set(response.json()) == {"code", "message", "details"}
    assert response.json()["code"] == code


def test_job_result_survives_service_restart(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        created = submit(client, upload(client))
        assert created.status_code == 201
        assert created.json()["status"] == "uploaded"
        job_id = created.json()["id"]
        result = client.get(f"/jobs/{job_id}")
        assert result.status_code == 200
        assert result.json()["status"] == "processed"
        assert result.json()["result"] == {"text": "hello world"}
    with TestClient(create_app(tmp_path)) as client:
        assert client.get(f"/jobs/{job_id}").json() == result.json()


def test_idempotency_reuses_job_without_running_processor_again(tmp_path, monkeypatch):
    original = TextExtractor.run
    calls = []

    def counted(self, document, params):
        calls.append(document.id)
        return original(self, document, params)

    monkeypatch.setattr(TextExtractor, "run", counted)
    with TestClient(create_app(tmp_path)) as client:
        document_id = upload(client)
        created = submit(client, document_id)
        assert created.status_code == 201
    with TestClient(create_app(tmp_path)) as client:
        duplicate = submit(client, document_id)
        assert duplicate.status_code == 200
        assert duplicate.json()["id"] == created.json()["id"]
        assert duplicate.json()["status"] == "processed"
        conflict = submit(client, document_id, operation="stats")
        assert_error(conflict, 409, "idempotency_conflict")
    assert calls == [document_id]


def test_validation_and_transition_have_consistent_errors(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        document_id = upload(client)
        assert_error(submit(client, document_id, operation="convert"), 400, "unknown_operation")
        assert_error(submit(client, document_id, params={"unexpected": True}), 400, "invalid_params")
        assert_error(submit(client, document_id, status="processed"), 400, "invalid_params")
        assert_error(submit(client, str(uuid4())), 404, "document_not_found")
        assert_error(client.post("/jobs", json={}), 400, "missing_idempotency_key")
        assert_error(client.post("/documents"), 400, "invalid_params")
        assert_error(client.get(f"/jobs/{uuid4()}"), 404, "job_not_found")
        job_id = submit(client, document_id).json()["id"]
        assert_error(client.post(f"/jobs/{job_id}/cancel"), 409, "invalid_transition")
        assert_error(client.get(f"/jobs/{job_id}/result"), 409, "result_not_ready")


def test_request_limits(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        assert_error(
            client.post("/jobs", content=b" " * (MAX_JOB_BYTES + 1), headers={"Idempotency-Key": "x"}),
            413, "payload_too_large",
        )
        assert_error(
            client.post("/documents", files={"file": ("large.txt", b"x" * (MAX_FILE_BYTES + 1))}),
            413, "file_too_large",
        )


def test_cancellation_is_repeatable_and_pending_jobs_are_recovered(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        document_id = upload(client)
        store = SQLiteJobStore(tmp_path / "jobs.sqlite")

        def persisted(key):
            body = {"document_id": document_id, "operation": "extract_text"}
            return store.create(key, body, **body, params={}).record

        cancelled = persisted("cancel")
        pending = persisted("pending")
        processing = persisted("processing")
        processing.job.queue()
        processing = store.save(processing)
        processing.job.start()
        store.save(processing)
        path = f"/jobs/{cancelled.job.id}/cancel"
        assert client.post(path).json()["status"] == "cancelled"
        assert client.post(path).json()["status"] == "cancelled"

    with TestClient(create_app(tmp_path)) as client:
        interrupted = client.get(f"/jobs/{processing.job.id}").json()
        assert interrupted["status"] == "failed"
        assert interrupted["error"]["code"] == "interrupted"
    assert store.get(pending.job.id).job.result == {"text": "hello world"}


def test_internal_errors_return_public_message(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("Private database diagnostics")

    with TestClient(create_app(tmp_path), raise_server_exceptions=False) as client:
        monkeypatch.setattr(SQLiteJobStore, "get", broken)
        response = client.get(f"/jobs/{uuid4()}")
        assert_error(response, 500, "internal_error")
        assert response.json()["details"] == {}
        assert "Private database diagnostics" not in response.text


def test_openapi_file_matches_http_contract(tmp_path):
    path = Path(__file__).resolve().parents[1] / "docs/api/openapi.yaml"
    documented = yaml.safe_load(path.read_text(encoding="utf-8"))
    actual = create_app(tmp_path).openapi()

    def operations(schema):
        for path, methods in schema["paths"].items():
            for method, operation in methods.items():
                yield (path, method, operation.get("parameters", []), operation.get("requestBody"),
                       operation["responses"])

    assert list(operations(documented)) == list(operations(actual))
    assert documented["components"]["schemas"] == actual["components"]["schemas"]
