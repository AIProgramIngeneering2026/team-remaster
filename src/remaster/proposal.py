"""Operator decisions are separate from the immutable translation result."""

from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import computed_field, BaseModel, ConfigDict, Field

from remaster.advisor import Advice


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: Literal["accepted", "rejected"]
    comment: str = Field(pattern=r"\S")


class Decision(DecisionRequest):
    decided_at: datetime


class Proposal(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    job_id: str
    advice: Advice
    decision: Decision | None = None

    @computed_field
    @property
    def status(self) -> Literal["pending", "accepted", "rejected"]:
        return self.decision.choice if self.decision else "pending"
