from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.engagement import Scope
from dnoscanner.domain.ids import EngagementId, EvidenceId, ObservationId, WorkspaceId


class BrowserModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BrowserCaptureRequest(BrowserModel):
    workspace_id: WorkspaceId
    engagement_id: EngagementId
    url: str
    role: str
    scope: Scope
    storage_state: dict[str, Any] = Field(default_factory=dict)
    full_page: bool = True
    trace: bool = False
    timeout_seconds: float = Field(30, ge=1, le=120)
    max_requests: int = Field(50, ge=1, le=1000)


class BrowserLogEntry(BrowserModel):
    type: str
    text: str
    location_url: str = ""


class BrowserForm(BrowserModel):
    action: str
    method: str = "GET"
    fields: tuple[str, ...] = ()


class BrowserCapture(BrowserModel):
    screenshot: bytes
    dom: bytes
    console: tuple[BrowserLogEntry, ...] = ()
    page_errors: tuple[str, ...] = ()
    trace: bytes | None = None
    final_url: str
    title: str
    status_code: int | None = Field(default=None, ge=100, le=599)
    request_count: int = Field(ge=1)
    target_build: str = "unknown"
    links: tuple[str, ...] = ()
    forms: tuple[BrowserForm, ...] = ()


class BrowserCaptureResult(BrowserModel):
    observation_id: ObservationId
    evidence_ids: tuple[EvidenceId, ...]
    status_code: int | None
    console_count: int = Field(ge=0)
    page_error_count: int = Field(ge=0)
    trace_captured: bool
