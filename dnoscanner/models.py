from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

SEVERITIES = ("info", "low", "medium", "high")


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class Origin:
    scheme: str
    host: str
    port: int

    @property
    def key(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def base_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"


@dataclass(frozen=True)
class Task:
    id: str
    kind: str
    target: str
    phase: int
    path: str = "/"
    attempt: int = 0

    @staticmethod
    def create(kind: str, target: str, phase: int, path: str = "/") -> Task:
        identity = f"{kind}\0{target}\0{path}"
        task_id = hashlib.sha256(identity.encode()).hexdigest()[:20]
        return Task(task_id, kind, target, phase, path)

    def retry(self) -> Task:
        return Task(self.id, self.kind, self.target, self.phase, self.path, self.attempt + 1)


@dataclass
class Finding:
    check: str
    target: str
    title: str
    severity: str
    confidence: str
    summary: str
    remediation: str
    evidence: dict[str, Any]
    id: str = ""
    created_at: str = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"Invalid severity: {self.severity}")
        if not self.id:
            identity = f"{self.check}\0{self.target}\0{self.title}\0{self.summary}"
            self.id = hashlib.sha256(identity.encode()).hexdigest()[:20]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Finding:
        return cls(**data)


@dataclass
class TaskResult:
    findings: list[Finding] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)
