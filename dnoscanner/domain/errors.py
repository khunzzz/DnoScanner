from __future__ import annotations


class DomainError(ValueError):
    pass


class InvariantViolation(DomainError):
    pass


class InvalidTransition(DomainError):
    pass
