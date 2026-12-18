from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from pydantic.dataclasses import dataclass

from .common import require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import ActionId, BudgetId, EngagementId, ReservationId, new_id


@dataclass(frozen=True, slots=True)
class Usage:
    actions: int = 0
    side_effects: int = 0
    requests: int = 0
    tokens: int = 0
    cost_minor: int = 0

    def __post_init__(self) -> None:
        if any(value < 0 for value in self.values):
            raise InvariantViolation("Usage values cannot be negative")

    @property
    def values(self) -> tuple[int, int, int, int, int]:
        return self.actions, self.side_effects, self.requests, self.tokens, self.cost_minor

    def add(self, other: Usage) -> Usage:
        return Usage(*(left + right for left, right in zip(self.values, other.values, strict=True)))

    def subtract(self, other: Usage) -> Usage:
        return Usage(*(left - right for left, right in zip(self.values, other.values, strict=True)))

    def fits(self, limit: Usage) -> bool:
        return all(used <= allowed or allowed == 0 for used, allowed in zip(self.values, limit.values, strict=True))


@dataclass(frozen=True, slots=True)
class BudgetReservation:
    id: ReservationId
    action_id: ActionId
    estimate: Usage
    created_at: datetime

    def __post_init__(self) -> None:
        require_utc(self.created_at, "reservation creation time")


@dataclass(frozen=True, slots=True)
class BudgetAccount:
    id: BudgetId
    engagement_id: EngagementId
    limits: Usage
    reserved: Usage
    settled: Usage
    reservations: tuple[BudgetReservation, ...]
    version: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if self.version < 1:
            raise InvariantViolation("Budget version must be positive")
        require_utc(self.created_at, "budget creation time")
        require_utc(self.updated_at, "budget update time")
        if self.updated_at < self.created_at:
            raise InvariantViolation("Budget update cannot precede creation")
        if len({reservation.id for reservation in self.reservations}) != len(self.reservations):
            raise InvariantViolation("Budget reservation IDs must be unique")
        if len({reservation.action_id for reservation in self.reservations}) != len(self.reservations):
            raise InvariantViolation("Only one active reservation is allowed per action")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        limits: Usage,
        *,
        created_at: datetime | None = None,
    ) -> BudgetAccount:
        now = created_at or utc_now()
        return cls(
            BudgetId(new_id()),
            engagement_id,
            limits,
            Usage(),
            Usage(),
            (),
            1,
            now,
            now,
        )

    def reserve(
        self,
        action_id: ActionId,
        estimate: Usage,
        now: datetime,
        *,
        reservation_id: ReservationId | None = None,
    ) -> BudgetAccount:
        self._validate_time(now)
        if any(reservation.action_id == action_id for reservation in self.reservations):
            raise InvalidTransition(f"Action {action_id} already has a budget reservation")
        if not self.settled.add(self.reserved).add(estimate).fits(self.limits):
            raise InvariantViolation("Budget limit would be exceeded")
        reservation = BudgetReservation(reservation_id or ReservationId(new_id()), action_id, estimate, now)
        return self._change(
            now,
            reserved=self.reserved.add(estimate),
            reservations=(*self.reservations, reservation),
        )

    def settle(self, action_id: ActionId, actual: Usage, now: datetime) -> BudgetAccount:
        reservation = self._reservation(action_id)
        return self._change(
            now,
            reserved=self.reserved.subtract(reservation.estimate),
            settled=self.settled.add(actual),
            reservations=self._without(reservation.id),
        )

    def release(self, action_id: ActionId, now: datetime) -> BudgetAccount:
        reservation = self._reservation(action_id)
        return self._change(
            now,
            reserved=self.reserved.subtract(reservation.estimate),
            reservations=self._without(reservation.id),
        )

    def reservation(self, action_id: ActionId) -> BudgetReservation | None:
        for reservation in self.reservations:
            if reservation.action_id == action_id:
                return reservation
        return None

    def _reservation(self, action_id: ActionId) -> BudgetReservation:
        reservation = self.reservation(action_id)
        if reservation is None:
            raise InvalidTransition(f"Action {action_id} has no active budget reservation")
        return reservation

    def _without(self, reservation_id: ReservationId) -> tuple[BudgetReservation, ...]:
        return tuple(reservation for reservation in self.reservations if reservation.id != reservation_id)

    def _validate_time(self, now: datetime) -> None:
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Budget time cannot move backwards")

    def _change(self, now: datetime, **changes: object) -> BudgetAccount:
        self._validate_time(now)
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
