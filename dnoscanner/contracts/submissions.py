from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from .workflows import IntentWorkflowInput


class ActionSubmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workflow_id: str
    input: IntentWorkflowInput
    duplicate: bool = False
