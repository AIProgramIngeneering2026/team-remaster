"""Persistence contract shared by the HTTP layer and the storage adapters."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
from typing import Any, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from remaster.proposal import Decision, Proposal

from remaster.domain.job import Job, JobStatus


KEY_LIFETIME = timedelta(hours=24)


def utc_now() -> datetime:
    return datetime.now(UTC)


class IdempotencyConflict(Exception):
    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        super().__init__("Idempotency key belongs to a different request")


class ConcurrentJobUpdate(Exception):
    """The Job was changed by another caller after it was read."""


@dataclass(frozen=True, slots=True)
class StoredJob:
    job: Job
    document_id: str
    operation: str
    params: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    revision: int = 0


@dataclass(frozen=True, slots=True)
class CreateJobResult:
    record: StoredJob
    created: bool


def encode_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class JobStore(Protocol):
    def proposal_for(self, job_id: str) -> "Proposal | None": ...

    def publish(self, proposal: "Proposal") -> "Proposal": ...

    def decide(self, proposal_id: str, decision: "Decision") -> "Proposal | None": ...

    def create(
        self,
        key: str,
        request_body: dict[str, Any],
        *,
        document_id: str,
        operation: str,
        params: dict[str, Any],
    ) -> CreateJobResult:
        """Take a validated request and atomically create or replay its Job."""
        ...

    def get(self, job_id: str) -> StoredJob | None: ...

    def ping(self) -> bool:
        """Return whether the mandatory storage is currently reachable."""
        ...

    def ids_in(self, *statuses: JobStatus) -> list[str]: ...

    def save(self, record: StoredJob) -> StoredJob:
        """Persist state and outcome together, rejecting stale revisions."""
        ...
