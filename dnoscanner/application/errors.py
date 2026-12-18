from __future__ import annotations

from uuid import UUID


class ApplicationError(RuntimeError):
    pass


class AggregateNotFound(ApplicationError):
    def __init__(self, aggregate_type: str, aggregate_id: UUID) -> None:
        super().__init__(f"{aggregate_type} {aggregate_id} was not found in the workspace")


class AggregateAlreadyExists(ApplicationError):
    def __init__(self, aggregate_type: str, aggregate_id: UUID) -> None:
        super().__init__(f"{aggregate_type} {aggregate_id} already exists")


class OptimisticConcurrencyError(ApplicationError):
    def __init__(self, aggregate_type: str, aggregate_id: UUID, expected_version: int) -> None:
        super().__init__(f"{aggregate_type} {aggregate_id} is not at expected version {expected_version}")
