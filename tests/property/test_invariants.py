from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from hypothesis import given, settings
from hypothesis import strategies as st

from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.execution import ActionSpec
from dnoscanner.domain.ids import EngagementId, new_id

json_scalars = st.none() | st.booleans() | st.integers(-1_000_000, 1_000_000) | st.text(max_size=20)
json_values = st.recursive(
    json_scalars,
    lambda children: (
        st.lists(children, max_size=5) | st.dictionaries(st.text(min_size=1, max_size=10), children, max_size=5)
    ),
    max_leaves=10,
)
json_objects = st.dictionaries(st.text(min_size=1, max_size=10), json_values, max_size=5)
usage_values = st.integers(0, 1_000_000)
usages = st.builds(
    Usage,
    actions=usage_values,
    side_effects=usage_values,
    requests=usage_values,
    tokens=usage_values,
    cost_minor=usage_values,
)


@settings(max_examples=30, deadline=None)
@given(payload=json_objects)
def test_fingerprints_are_independent_of_mapping_order(payload: dict) -> None:
    direct = Fingerprint.create("property", payload)
    reversed_payload = dict(reversed(list(payload.items())))

    assert direct == Fingerprint.create("property", reversed_payload)
    assert direct != Fingerprint.create("other", payload)


@settings(max_examples=30, deadline=None)
@given(parameters=json_objects)
def test_action_spec_canonical_round_trip(parameters: dict) -> None:
    action = ActionSpec.create("property", "local", parameters)

    assert action.parameters == parameters
    assert (
        action.fingerprint
        == ActionSpec.create("property", "local", dict(reversed(list(parameters.items())))).fingerprint
    )


@settings(max_examples=20, deadline=None)
@given(payload=json_objects)
def test_event_contract_round_trip(payload: dict) -> None:
    event = EventEnvelope.create(
        event_type="property.tested",
        schema_version=1,
        occurred_at=datetime(2026, 1, 1, tzinfo=UTC),
        workspace_id=uuid4(),
        aggregate_type="property",
        aggregate_id=uuid4(),
        aggregate_version=1,
        actor="property",
        correlation_id=uuid4(),
        payload=payload,
    )

    assert EventEnvelope.model_validate_json(event.to_canonical_bytes()) == event


@settings(max_examples=30, deadline=None)
@given(estimate=usages, actual=usages)
def test_budget_conservation_after_settlement(estimate: Usage, actual: Usage) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    from dnoscanner.domain.ids import ActionId

    account = BudgetAccount.create(EngagementId(new_id()), Usage(), created_at=now)
    account = account.reserve(ActionId(new_id()), estimate, now)
    reserved = account.reserved
    action_id = account.reservations[0].action_id
    account = account.settle(action_id, actual, now)

    assert reserved == estimate
    assert account.reserved == Usage()
    assert account.settled == actual
    assert account.settled.add(account.reserved) == actual
