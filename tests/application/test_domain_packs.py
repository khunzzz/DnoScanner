from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.domain_packs import DomainPackService
from dnoscanner.application.observations import ObservationService
from dnoscanner.domain.business import BusinessInvariant, DomainPack, WorkflowTransition
from dnoscanner.domain.coverage import CoverageState, WorkflowCoverageCell
from dnoscanner.domain.engagement import Engagement, Scope
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.graphs import GraphKind
from dnoscanner.domain.ids import EvidenceId, new_id
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_coupon_refund_domain_pack_builds_bpg_and_coverage(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.commit()
    invariant = BusinessInvariant.create(
        "coupon-refund",
        "A coupon can be redeemed only once per account",
        "user_a",
        "coupon",
    )
    transitions = (
        WorkflowTransition(
            "coupon-refund",
            "redeem",
            "created",
            "paid",
            "user_a",
            "redeem_coupon",
            (invariant.id,),
        ),
        WorkflowTransition(
            "coupon-refund",
            "refund",
            "paid",
            "refunded",
            "user_a",
            "refund_order",
            (invariant.id,),
        ),
    )
    pack = DomainPack.create(
        engagement.id,
        "shop",
        "1.0.0",
        transitions,
        (invariant,),
        references=("internal:coupon-policy",),
        created_at=now,
    )
    service = DomainPackService(
        lambda: InMemoryUnitOfWork(state),
        ObservationService(lambda: InMemoryUnitOfWork(state), FixedClock(now)),
        FixedClock(now),
    )

    installed = await service.install(workspace_id, pack, actor="operator", correlation_id=uuid4())
    duplicate = await service.install(workspace_id, pack, actor="operator", correlation_id=uuid4())

    assert not installed.duplicate and duplicate.duplicate
    async with InMemoryUnitOfWork(state) as uow:
        graph = await uow.graphs.get(workspace_id, engagement.id, GraphKind.BUSINESS_PROCESS)
        coverage = await uow.coverage.list(workspace_id, engagement.id)
        assert graph is not None
        assert {node.kind for node in graph.nodes} >= {"workflow", "transition", "state", "invariant", "resource"}
        assert len(coverage) == 2
        assert all(item.state == CoverageState.UNEXPLORED for item in coverage)
        await uow.commit()

    with pytest.raises(InvariantViolation, match="evidence"):
        invariant.assess("refuted", ())

    assessed = await service.assess(
        workspace_id,
        installed.pack.id,
        invariant.id,
        "refuted",
        (EvidenceId(new_id()),),
        actor="verifier",
        correlation_id=uuid4(),
    )
    assert assessed.status == "refuted"
    async with InMemoryUnitOfWork(state) as uow:
        coverage = await uow.coverage.list(workspace_id, engagement.id)
        assert any(
            isinstance(item.cell, WorkflowCoverageCell) and item.state == CoverageState.COVERED for item in coverage
        )
        await uow.commit()
