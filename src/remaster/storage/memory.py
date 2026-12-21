"""In-memory JobStore for tests that do not need SQLite."""

from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from remaster.proposal import Decision, Proposal
from remaster.domain.job import Job, JobStatus
from remaster.domain.job_store import (
    KEY_LIFETIME,
    ConcurrentJobUpdate,
    CreateJobResult,
    IdempotencyConflict,
    StoredJob,
    encode_json,
    utc_now,
)


class MemoryJobStore:
    def __init__(self, *, clock: Callable[[], datetime] = utc_now) -> None:
        self._clock = clock
        self._lock = Lock()
        self._proposals: dict[str, Proposal] = {}
        self._jobs: dict[str, StoredJob] = {}
        self._keys: dict[str, tuple[str, str, datetime]] = {}

    def proposal_for(self, job_id: str) -> Proposal | None:
        with self._lock:
            return deepcopy(self._proposals.get(job_id))

    def publish(self, proposal: Proposal) -> Proposal:
        with self._lock:
            return deepcopy(self._proposals.setdefault(proposal.job_id, deepcopy(proposal)))

    def decide(self, proposal_id: str, decision: Decision) -> Proposal | None:
        with self._lock:
            for proposal in self._proposals.values():
                if proposal.id == proposal_id:
                    if proposal.decision is None:
                        proposal.decision = deepcopy(decision)
                    return deepcopy(proposal)
            return None

    def create(
        self,
        key: str,
        request_body: dict[str, Any],
        *,
        document_id: str,
        operation: str,
        params: dict[str, Any],
    ) -> CreateJobResult:
        body = encode_json(request_body)
        with self._lock:
            now = self._clock().astimezone(UTC)
            prior = self._keys.get(key)
            if prior is not None:
                original_body, job_id, expires_at = prior
                if expires_at > now:
                    if body != original_body:
                        raise IdempotencyConflict(job_id)
                    return CreateJobResult(deepcopy(self._jobs[job_id]), created=False)

            record = StoredJob(Job(), document_id, operation, deepcopy(params), now, now)
            self._jobs[record.job.id] = record
            self._keys[key] = (body, record.job.id, now + KEY_LIFETIME)
            return CreateJobResult(deepcopy(record), created=True)

    def ping(self) -> bool:
        return True

    def get(self, job_id: str) -> StoredJob | None:
        with self._lock:
            return deepcopy(self._jobs.get(job_id))

    def ids_in(self, *statuses: JobStatus) -> list[str]:
        with self._lock:
            return [job_id for job_id, record in self._jobs.items() if record.job.status in statuses]

    def save(self, record: StoredJob) -> StoredJob:
        with self._lock:
            prior = self._jobs.get(record.job.id)
            if prior is None or prior.revision != record.revision:
                raise ConcurrentJobUpdate(record.job.id)
            updated = replace(
                prior,
                job=deepcopy(record.job),
                updated_at=self._clock().astimezone(UTC),
                revision=prior.revision + 1,
            )
            self._jobs[record.job.id] = updated
            return deepcopy(updated)
