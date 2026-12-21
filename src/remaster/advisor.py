"""Read-only translation advice. Persistence and decisions belong to the caller."""

import asyncio
from collections.abc import Mapping
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from remaster.domain.job import JobStatus
from remaster.domain.job_store import StoredJob


class AdviceError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    field: Literal["status", "error_code"]
    value: str


class Advice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["review_translation", "check_provider", "manual_review"]
    reason: str = Field(pattern=r"\S")
    evidence: list[Evidence] = Field(min_length=1)
    confidence: float = Field(ge=0, le=1, allow_inf_nan=False)


class AdviceTool(Protocol):
    async def run(self, context: Mapping[str, str]) -> object: ...


def _action(context: Mapping[str, str]) -> str:
    if context["status"] == "processed":
        return "review_translation"
    if context["status"] == "failed" and context.get("error_code") == "translation_unavailable":
        return "check_provider"
    return "manual_review"


class MockAdvisor:
    async def run(self, context: Mapping[str, str]) -> dict:
        reasons = {
            "review_translation": "Перевод готов. Проверьте его качество.",
            "check_provider": "Проверьте доступность сервиса перевода.",
            "manual_review": "Перевод не завершён успешно. Разберите ошибку вручную.",
        }
        action = _action(context)
        return {
            "action": action,
            "reason": reasons[action],
            "evidence": [{"field": key, "value": value} for key, value in context.items()],
            "confidence": 0.9,
        }


async def analyze(record: StoredJob, tool: AdviceTool, *, timeout: float = 1.0) -> Advice:
    job = record.job
    if record.operation != "translate" or job.status not in {
        JobStatus.PROCESSED, JobStatus.FAILED, JobStatus.REJECTED,
    }:
        raise AdviceError("job_not_analyzable")

    context = {"status": job.status.value}
    if job.error is not None:
        context["error_code"] = job.error.code

    try:
        async with asyncio.timeout(timeout):
            raw = await tool.run(context.copy())
    except TimeoutError:
        raise AdviceError("advisor_timeout") from None

    try:
        advice = Advice.model_validate(raw)
    except ValidationError:
        raise AdviceError("invalid_advice") from None

    if advice.action != _action(context) or any(
        context.get(fact.field) != fact.value for fact in advice.evidence
    ):
        raise AdviceError("invalid_advice")
    return advice
