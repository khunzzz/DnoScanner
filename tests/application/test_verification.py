from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.validator import FindingValidator
from dnoscanner.application.verification import VerificationService
from dnoscanner.domain.engagement import Scope
from dnoscanner.domain.evidence import EvidenceQuote, EvidenceRole
from dnoscanner.domain.finding import FindingLifecycle, HandlingState, VerificationState
from dnoscanner.domain.ids import AssetId
from dnoscanner.domain.verification import RunState, VerificationProfile
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.ports.verifiers import Verdict, VerificationContext, VerifierProposal

from .test_validator import make_finding, running_engagement


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


class FakeVerifier:
    def __init__(self, verdict: Verdict = Verdict.CONFIRMED) -> None:
        self._verdict = verdict
        self.contexts: list[VerificationContext] = []

    async def verify(self, context: VerificationContext) -> VerifierProposal:
        self.contexts.append(context)
        return VerifierProposal(verdict=self._verdict, notes=(f"Verifier decision: {self._verdict.value}",))


async def setup(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
    verifier: FakeVerifier,
    *,
    forged_quote: bool = False,
    link_goal: bool = False,
):
    engagement = running_engagement(scope, now)
    store = LocalArtifactStore(tmp_path)
    finding, evidence = await make_finding(engagement, asset_id, store, now)
    if forged_quote:
        proof = next(item for item in evidence.values() if item.role == EvidenceRole.PROOF)
        evidence[proof.id] = replace(proof, quote=EvidenceQuote("forged", 0, 6))
    finding = replace(
        finding,
        lifecycle=FindingLifecycle.CANDIDATE,
        version=2,
        goal_ids=(engagement.goals[0].id,) if link_goal else (),
    )
    state = InMemoryState()
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.findings.add(engagement.workspace_id, finding)
        for item in evidence.values():
            await uow.artifacts.add(engagement.workspace_id, item.artifact)
            await uow.evidence.add(engagement.workspace_id, item)
        await uow.commit()
    service = VerificationService(
        lambda: InMemoryUnitOfWork(state),
        FixedClock(now),
        FindingValidator(store),
        verifier,
    )
    return service, engagement, finding, state


@pytest.mark.asyncio
async def test_independent_confirmation_and_retest_lineage(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
) -> None:
    verifier = FakeVerifier()
    service, engagement, finding, _ = await setup(scope, now, asset_id, tmp_path, verifier)

    run = await service.start_validation(
        engagement.workspace_id,
        finding.id,
        "build-1",
        actor="verifier",
        correlation_id=uuid4(),
    )
    confirmed = await service.complete(
        engagement.workspace_id,
        run.id,
        run.version,
        VerificationProfile("generic", 1),
        actor="verifier",
        correlation_id=uuid4(),
    )

    assert confirmed.finding.verification == VerificationState.CONFIRMED
    assert confirmed.run.state == RunState.CONFIRMED
    assert confirmed.verifier_called
    assert len(verifier.contexts) == 1
    assert not hasattr(verifier.contexts[0], "summary")

    retest = await service.start_retest(
        engagement.workspace_id,
        finding.id,
        confirmed.run.id,
        "build-2",
        actor="retester",
        correlation_id=uuid4(),
    )
    assert retest.parent_run_id == confirmed.run.id

    stale = await service.complete(
        engagement.workspace_id,
        retest.id,
        retest.version,
        VerificationProfile("generic", 1),
        actor="retester",
        correlation_id=uuid4(),
    )

    assert stale.finding.verification == VerificationState.INCONCLUSIVE
    assert stale.finding.handling == HandlingState.REOPENED
    assert stale.run.state == RunState.INCONCLUSIVE
    assert any(issue.code == "stale_evidence" for issue in stale.report.issues)
    assert not stale.verifier_called
    assert confirmed.run.state == RunState.CONFIRMED


@pytest.mark.asyncio
async def test_invalid_evidence_is_inconclusive_without_llm(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
) -> None:
    verifier = FakeVerifier()
    service, engagement, finding, _ = await setup(scope, now, asset_id, tmp_path, verifier, forged_quote=True)
    run = await service.start_validation(
        engagement.workspace_id,
        finding.id,
        "build-1",
        actor="verifier",
        correlation_id=uuid4(),
    )

    result = await service.complete(
        engagement.workspace_id,
        run.id,
        run.version,
        VerificationProfile("generic", 1),
        actor="verifier",
        correlation_id=uuid4(),
    )

    assert result.finding.verification == VerificationState.INCONCLUSIVE
    assert result.run.state == RunState.INCONCLUSIVE
    assert not result.verifier_called
    assert not verifier.contexts
    assert any(issue.code == "quote_mismatch" for issue in result.report.issues)


@pytest.mark.asyncio
async def test_verifier_can_reject_valid_evidence(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
) -> None:
    verifier = FakeVerifier(Verdict.REJECTED)
    service, engagement, finding, _ = await setup(scope, now, asset_id, tmp_path, verifier)
    run = await service.start_validation(
        engagement.workspace_id,
        finding.id,
        "build-1",
        actor="verifier",
        correlation_id=uuid4(),
    )

    result = await service.complete(
        engagement.workspace_id,
        run.id,
        run.version,
        VerificationProfile("generic", 1),
        actor="verifier",
        correlation_id=uuid4(),
    )

    assert result.finding.verification == VerificationState.REJECTED
    assert result.run.state == RunState.REJECTED
    assert result.verifier_called


@pytest.mark.asyncio
async def test_confirmation_records_linked_goal_proof_atomically(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
) -> None:
    service, engagement, finding, state = await setup(
        scope,
        now,
        asset_id,
        tmp_path,
        FakeVerifier(),
        link_goal=True,
    )
    run = await service.start_validation(
        engagement.workspace_id,
        finding.id,
        actor="verifier",
        correlation_id=uuid4(),
    )

    result = await service.complete(
        engagement.workspace_id,
        run.id,
        run.version,
        VerificationProfile("generic", 1),
        actor="verifier",
        correlation_id=uuid4(),
    )

    assert result.run.target_build == "build-1"
    async with InMemoryUnitOfWork(state) as uow:
        states = await uow.planning.list(engagement.workspace_id, engagement.id)
        await uow.commit()
    assert len(states) == 1
    assert states[0].goal_proofs[0].goal_id == engagement.goals[0].id
    assert set(states[0].goal_proofs[0].evidence_ids) == {item.evidence_id for item in finding.evidence}
    event = next(item for item in state.events if item.event_type == "verification.completed")
    assert event.payload["proven_goal_ids"] == [str(engagement.goals[0].id)]
