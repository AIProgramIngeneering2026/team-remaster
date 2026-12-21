import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from remaster.advisor import MockAdvisor
from remaster.api import create_app
from remaster.storage.memory import MemoryJobStore
from remaster.storage.sqlite import SQLiteJobStore
from remaster.translation_client import TranslationClient


ACCEPT = {"choice": "accepted", "comment": "Review manually"}
REJECT = {"choice": "rejected", "comment": "No change"}


def seed(store, *, running=False):
    body = {"document_id": str(uuid4()), "operation": "translate"}
    row = store.create(str(uuid4()), body, **body, params={}).record
    row.job.queue()
    row = store.save(row)
    row.job.start()
    row = store.save(row)
    if not running:
        row.job.complete({"text": "bonjour"})
        store.save(row)
    return f"/jobs/{row.job.id}"


@pytest.mark.parametrize("success,decision", [(True, ACCEPT), (False, REJECT)])
def test_operator_never_repeats_translation(tmp_path, success, decision):
    calls = []

    def provider(request):
        calls.append(request.url.path)
        return httpx.Response(200 if success else 400, json={"translatedText": "bonjour"})

    translator = TranslationClient("https://test.invalid", transport=httpx.MockTransport(provider))
    with TestClient(create_app(tmp_path, translation=translator)) as client:
        doc = client.post("/documents", files={"file": ("source.txt", b"hello")}).json()
        job = client.post("/jobs", headers={"Idempotency-Key": str(uuid4())}, json={
            "operation": "translate", "document_id": doc["document_id"],
            "params": {"source_lang": "en", "target_lang": "fr"},
        }).json()
        url = "/jobs/" + job["id"]
        original = client.get(url).json()
        assert original["status"] == ("processed" if success else "failed")
        assert calls == ["/translate"]
        path = url + "/proposal"
        assert client.get(path).status_code == 404
        proposal = client.post(path).json()
        assert proposal["decision"] is None and proposal["status"] == "pending"
        target = "/proposals/" + proposal["id"] + "/decision"
        for bad in ({"choice": "accepted"}, dict(decision, comment="  "), dict(decision, choice="x")):
            assert client.post(target, json=bad).status_code == 400
        assert client.get(path).json() == proposal
        first = client.post(target, json=decision).json()
        assert first["status"] == decision["choice"]
        assert first["decision"]["comment"] == decision["comment"]
        assert first["decision"]["decided_at"]
        assert client.post(target, json=decision).json() == first
        assert client.post(target, json=dict(decision, comment="changed")).status_code == 409
        assert client.post(path).json() == client.get(path).json() == first
        assert client.get(url).json() == original
        assert calls == ["/translate"]


def test_preconditions(tmp_path):
    class Unexpected:
        async def run(self, context):
            pytest.fail("Tool called before eligibility check")

    store = MemoryJobStore()
    with TestClient(create_app(tmp_path, store=store, advisor=Unexpected())) as client:
        assert client.post(f"/jobs/{uuid4()}/proposal").status_code == 404
        url = seed(store, running=True)
        assert client.post(url + "/proposal").status_code == 409
        assert client.post(f"/proposals/{uuid4()}/decision", json=ACCEPT).status_code == 404


@pytest.mark.parametrize("fault", ["timeout", "action", "evidence", "confidence", "decision"])
def test_no_partial_write_and_recovery(tmp_path, fault):
    class FaultOnce(MockAdvisor):
        calls = 0

        async def run(self, context):
            self.calls += 1
            response = await super().run(context)
            if self.calls == 1:
                if fault == "timeout":
                    await asyncio.sleep(5)
                response[fault] = {
                    "action": "translate_again",
                    "evidence": [{"field": "status", "value": "failed"}],
                    "confidence": 1.1, "decision": "accepted",
                }[fault]
            return response

    store, tool = SQLiteJobStore(tmp_path / "data.db"), FaultOnce()
    with TestClient(create_app(tmp_path, store=store, advisor=tool)) as client:
        url = seed(store)
        original = client.get(url).json()
        path = url + "/proposal"
        failure = client.post(path)
        assert failure.status_code == (504 if fault == "timeout" else 502)
        assert client.get(path).status_code == 404
        assert client.post(path).json()["status"] == "pending"
        assert client.post(path).status_code == 200
        assert tool.calls == 2
        assert client.get(url).json() == original


def race(store, tmp_path):
    class ConcurrentTool(MockAdvisor):
        async def run(self, context):
            response = await super().run(context)
            response["reason"] = str(uuid4())
            await asyncio.wait_for(ready.wait(), 0.8)
            return response

    ready = asyncio.Barrier(2)
    with TestClient(create_app(tmp_path, store=store, advisor=ConcurrentTool())) as client:
        path = seed(store) + "/proposal"
        with ThreadPoolExecutor(2) as pool:
            a, b = pool.map(client.post, [path, path])
            assert a.status_code == b.status_code == 200
            assert a.json() == b.json()
            target = "/proposals/" + a.json()["id"] + "/decision"
            start = Barrier(2)

            def vote(body):
                start.wait(timeout=5)
                return client.post(target, json=body)

            winner, loser = sorted(pool.map(vote, [ACCEPT, REJECT]), key=lambda r: r.status_code)
            assert (winner.status_code, loser.status_code) == (200, 409)
            assert client.get(path).json() == winner.json()


@pytest.mark.parametrize("backend", ["sqlite", "memory"])
def test_race(tmp_path, backend):
    race(SQLiteJobStore(tmp_path / "race.db") if backend == "sqlite" else MemoryJobStore(), tmp_path)
