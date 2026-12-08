"""Shapes for HR's queue of attendance corrections (regularisations and contractor disputes)."""

import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]
CorrectionStatus = Literal["pending", "approved", "rejected"]


class CorrectionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool
    note: Note | None = None

    @model_validator(mode="after")
    def _rejection_needs_a_note(self) -> "CorrectionDecision":
        if not self.approve and self.note is None:
            raise ValueError("Say why the request is being rejected.")
        return self


class CorrectionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    raised_as: Literal["site_manager", "contractor_dispute", "employee"]
    subject_kind: Literal["employee", "worker"]
    subject_name: str
    subject_code: str
    context: str | None = None
    work_date: date | None = None
    current_check_in_at: datetime | None = None
    current_check_out_at: datetime | None = None
    proposed_changes: dict[str, object]
    reason: str
    status: CorrectionStatus
    decision_note: str | None = None
    created_at: datetime
    decided_at: datetime | None = None
