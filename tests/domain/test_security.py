from __future__ import annotations

import pytest

from dnoscanner.domain.ids import new_id
from dnoscanner.domain.security import (
    AccessPolicy,
    AuthorizationError,
    Permission,
    Principal,
    Role,
    WorkspaceGrant,
)


def test_workspace_rbac_matrix_and_revocation() -> None:
    workspace_id = new_id()
    policy = AccessPolicy()
    viewer = Principal("viewer", (WorkspaceGrant(workspace_id, (Role.VIEWER,)),))
    operator = Principal("operator", (WorkspaceGrant(workspace_id, (Role.OPERATOR,)),))
    worker = Principal("worker", (WorkspaceGrant(workspace_id, (Role.WORKER,)),))
    admin = Principal("admin", (WorkspaceGrant(workspace_id, (Role.ADMIN,)),))

    policy.authorize(viewer, workspace_id, Permission.READ)
    policy.authorize(operator, workspace_id, Permission.CONTROL)
    policy.authorize(operator, workspace_id, Permission.APPROVE)
    policy.authorize(worker, workspace_id, Permission.EXECUTE)
    policy.authorize(admin, workspace_id, Permission.ADMIN)

    for principal, target_id, permission in (
        (viewer, workspace_id, Permission.CONTROL),
        (operator, workspace_id, Permission.EXECUTE),
        (worker, workspace_id, Permission.APPROVE),
        (admin, new_id(), Permission.READ),
    ):
        with pytest.raises(AuthorizationError):
            policy.authorize(principal, target_id, permission)
    with pytest.raises(AuthorizationError, match="revoked"):
        policy.authorize(Principal("revoked", admin.grants, revoked=True), workspace_id, Permission.READ)
