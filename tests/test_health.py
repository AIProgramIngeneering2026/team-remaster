from fastapi.testclient import TestClient
import pytest

from remaster.api import create_app
from remaster.storage.factory import store_from_database_url
from remaster.storage.memory import MemoryJobStore
from remaster.storage.sqlite import SQLiteJobStore


class ToggledStore(MemoryJobStore):
    def __init__(self) -> None:
        super().__init__()
        self.available = True

    def ping(self) -> bool:
        return self.available


def test_liveness_and_readiness_track_database_availability(tmp_path):
    store = ToggledStore()
    with TestClient(create_app(tmp_path, store=store)) as client:
        live = client.get("/health/live")
        assert (live.status_code, live.json()) == (200, {"status": "alive"})
        ready = client.get("/health/ready")
        assert (ready.status_code, ready.json()) == (200, {"status": "ready"})

        store.available = False
        down = client.get("/health/ready")
        assert (down.status_code, down.json()) == (503, {"status": "not_ready"})
        still_live = client.get("/health/live")
        assert (still_live.status_code, still_live.json()) == (200, {"status": "alive"})

        store.available = True
        recovered = client.get("/health/ready")
        assert (recovered.status_code, recovered.json()) == (200, {"status": "ready"})


def test_health_ready_returns_not_ready_if_store_probe_raises(tmp_path):
    class BrokenStore(MemoryJobStore):
        def ping(self) -> bool:
            raise RuntimeError("secret database details")

    with TestClient(create_app(tmp_path, store=BrokenStore())) as client:
        response = client.get("/health/ready")
        assert (response.status_code, response.json()) == (503, {"status": "not_ready"})
        assert "secret database details" not in response.text
        assert client.get("/health/live").status_code == 200


def test_create_app_uses_database_url_from_environment(tmp_path, monkeypatch):
    database = tmp_path / "env-jobs.sqlite"
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + database.as_posix())
    monkeypatch.setenv("REMASTER_DATA_DIR", str(tmp_path / "storage"))

    with TestClient(create_app()) as client:
        assert client.get("/health/ready").status_code == 200
        created = client.post(
            "/documents", files={"file": ("note.txt", b"stored through env URL")},
        )
        assert created.status_code == 201
        job = client.post(
            "/jobs", headers={"Idempotency-Key": "env-key"},
            json={"document_id": created.json()["document_id"], "operation": "extract_text"},
        )
        assert job.status_code == 201
        assert client.get(f"/jobs/{job.json()['id']}").json()["result"] == {
            "text": "stored through env URL",
        }
    assert database.exists()


def test_store_from_database_url_rejects_unsupported_values(tmp_path):
    store = store_from_database_url("sqlite:///" + (tmp_path / "jobs.sqlite").as_posix())
    assert isinstance(store, SQLiteJobStore)
    with pytest.raises(ValueError):
        store_from_database_url("mysql://localhost/remaster")
    with pytest.raises(ValueError):
        store_from_database_url("sqlite://")
