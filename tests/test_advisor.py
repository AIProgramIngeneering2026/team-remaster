import asyncio
from unittest.mock import AsyncMock

import pytest

from remaster.advisor import AdviceError, MockAdvisor, analyze
from remaster.domain.job import Job, JobError, JobStatus
from remaster.domain.job_store import StoredJob, utc_now


def record(status="processed", code=None, operation="translate"):
    result = {"text": "private"} if status == "processed" else None
    error = JobError(code, "secret") if code else None
    job = Job.restore("J", JobStatus(status), result, error)
    now = utc_now()
    return StoredJob(job, "doc", operation, {"token": "secret"}, now, now)


@pytest.mark.parametrize("status, code, action", [
    ("processed", None, "review_translation"),
    ("failed", "translation_unavailable", "check_provider"),
    ("failed", "parse_error", "manual_review"),
    ("rejected", "unsupported_format", "manual_review"),
])
def test_advice(status, code, action):
    saved = record(status, code)
    tool = AsyncMock(wraps=MockAdvisor())
    advice = asyncio.run(analyze(saved, tool))
    expected = {"status": status}
    if code:
        expected["error_code"] = code
    tool.run.assert_awaited_once_with(expected)
    assert advice.action == action
    assert {item.field: item.value for item in advice.evidence} == expected
    assert saved.job == record(status, code).job


@pytest.mark.parametrize("saved", [
    record("processing"), record("queued"), record("cancelled"), record(operation="stats"),
])
def test_invalid_job_skips_tool(saved):
    tool = AsyncMock()
    with pytest.raises(AdviceError, match="job_not_analyzable"):
        asyncio.run(analyze(saved, tool))
    tool.run.assert_not_called()


@pytest.mark.parametrize("change", [
    {"action": "translate"}, {"action": "check_provider"}, {"reason": "  "},
    {"confidence": 1.1}, {"confidence": -1}, {"confidence": True}, {"confidence": "1"},
    {"decision": "accepted"}, {"status": "failed"}, {"evidence": []},
    {"evidence": [{"field": "status", "value": "processed"},
                  {"field": "error_code", "value": "invented"}]},
    {"evidence": [{"field": "status", "value": "failed"}]},
])
def test_reject_bad_answer_then_recover(change):
    saved = record()
    tool = AsyncMock()
    valid = asyncio.run(MockAdvisor().run({"status": "processed"}))
    tool.run.side_effect = [valid | change, valid]
    with pytest.raises(AdviceError, match="invalid_advice"):
        asyncio.run(analyze(saved, tool))
    assert asyncio.run(analyze(saved, tool)).model_dump() == valid


@pytest.mark.parametrize("confidence", [0, 1])
def test_confidence_boundaries(confidence):
    tool = AsyncMock()
    tool.run.return_value = asyncio.run(MockAdvisor().run({"status": "processed"}))
    tool.run.return_value["confidence"] = confidence
    assert asyncio.run(analyze(record(), tool)).confidence == confidence


def test_timeout():
    class SlowTool:
        async def run(self, context):
            await asyncio.sleep(10)

    with pytest.raises(AdviceError, match="advisor_timeout"):
        asyncio.run(analyze(record(), SlowTool(), timeout=0.001))
