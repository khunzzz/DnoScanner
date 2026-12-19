from __future__ import annotations

from enum import StrEnum

from pydantic.dataclasses import dataclass

from .errors import InvariantViolation
from .ids import WorkspaceId


class Role(StrEnum):
    VIEWER = "viewer"
    OPERATOR = "operator"
    WORKER = "worker"
    ADMIN = "admin"


class Permission(StrEnum):
    READ = "read"
    CONTROL = "control"
    APPROVE = "approve"
    EXECUTE = "execute"
    ADMIN = "admin"


class AuthorizationError(PermissionError):
    pass


class AuthenticationError(PermissionError):
    pass


@dataclass(frozen=True, slots=True)
class WorkspaceGrant:
    workspace_id: WorkspaceId
    roles: tuple[Role, ...]

    def __post_init__(self) -> None:
        if not self.roles or len(set(self.roles)) != len(self.roles):
            raise InvariantViolation("Workspace grant requires unique non-empty roles")


@dataclass(frozen=True, slots=True)
class Principal:
    subject: str
    grants: tuple[WorkspaceGrant, ...] = ()
    revoked: bool = False

    def __post_init__(self) -> None:
        if not self.subject.strip():
            raise InvariantViolation("Principal subject must not be empty")
        if len({item.workspace_id for item in self.grants}) != len(self.grants):
            raise InvariantViolation("Principal workspace grants must be unique")


class AccessPolicy:
    def authorize(self, principal: Principal, workspace_id: WorkspaceId, permission: Permission) -> None:
        if principal.revoked:
            raise AuthorizationError("Principal is revoked")
        grant = next((item for item in principal.grants if item.workspace_id == workspace_id), None)
        if grant is None:
            raise AuthorizationError("Workspace access is denied")
        roles = set(grant.roles)
        allowed = {
            Permission.READ: bool(roles),
            Permission.CONTROL: bool(roles & {Role.OPERATOR, Role.ADMIN}),
            Permission.APPROVE: bool(roles & {Role.OPERATOR, Role.ADMIN}),
            Permission.EXECUTE: bool(roles & {Role.WORKER, Role.ADMIN}),
            Permission.ADMIN: Role.ADMIN in roles,
        }
        if not allowed[permission]:
            raise AuthorizationError(f"Permission {permission.value} is denied")
