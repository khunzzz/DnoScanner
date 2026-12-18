from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class MailboxKind(StrEnum):
    MAILPIT = "mailpit"
    IMAP = "imap"


class MailboxModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class MailFilter(MailboxModel):
    recipient: str
    subject_contains: str = ""
    newer_than: datetime | None = None


class MailMessageSummary(MailboxModel):
    id: str
    subject: str
    recipients: tuple[str, ...]
    created_at: datetime | None = None


class MailChallenge(MailboxModel):
    otp: str | None = None
    links: tuple[str, ...] = ()
