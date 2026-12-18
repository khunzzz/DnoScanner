from __future__ import annotations

from datetime import datetime

import pytest
from pydantic import TypeAdapter

from dnoscanner.domain.common import canonical_json
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.execution import ActionSpec
from dnoscanner.domain.ids import WorkspaceId


def test_pydantic_domain_round_trip(scope: Scope, workspace_id: WorkspaceId, now: datetime) -> None:
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Access control", "Cross-role proof"),), now)
    adapter = TypeAdapter(Engagement)

    restored = adapter.validate_json(adapter.dump_json(engagement))

    assert restored == engagement


def test_action_spec_rejects_non_object_parameters() -> None:
    adapter = TypeAdapter(ActionSpec)
    action = adapter.validate_python(
        {"kind": "probe", "target": "example", "parameters_json": "{}", "side_effecting": False}
    )

    assert adapter.validate_json(adapter.dump_json(action)) == action


def test_canonical_json_rejects_non_standard_numbers() -> None:
    with pytest.raises(ValueError):
        canonical_json({"value": float("nan")})
