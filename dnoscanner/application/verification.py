from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.application.validator import FindingValidator
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.engagement import Engagement
from dnoscanner.domain.evidence import Evidence
from dnoscanner.domain.finding import Finding
from dnoscanner.domain.ids import EngagementId, EvidenceId, FindingId, GoalId, VerificationId, WorkspaceId
from dnoscanner.domain.planning import PlanningState
from dnoscanner.domain.verification import RunState, ValidationReport, VerificationProfile, VerificationRun
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.verifiers import Verdict, VerificationContext, VerifierProposal, VerifierRuntime


class VerificationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    finding: Finding
    run: VerificationRun
    report: ValidationReport
    verifier_called: bool


class VerificationService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        clock: Clock,
        validator: FindingValidator,
        verifier: VerifierRuntime,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._validator = validator
        self._verifier = verifier

    async def start_validation(
        self,
        workspace_id: WorkspaceId,
        finding_id: FindingId,
        target_build: str | None = None,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> VerificationRun:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            finding = await self._finding(uow, workspace_id, finding_id)
            target_build = target_build or await self._target_build(uow, workspace_id, finding)
            finding = finding.start_validation(now)
            run = VerificationRun.start(finding.engagement_id, finding.id, target_build, created_at=now)
            await uow.findings.save(workspace_id, finding, finding.version - 1)
            await uow.verification_runs.add(workspace_id, run)
            await self._event(uow, workspace_id, run, "verification.started", actor, correlation_id)
            await uow.commit()
        return run

    async def start_retest(
        self,
        workspace_id: WorkspaceId,
        finding_id: FindingId,
        parent_run_id: VerificationId,
        target_build: str,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> VerificationRun:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            parent = await uow.verification_runs.get(workspace_id, parent_run_id)
            if parent is None:
                raise AggregateNotFound("verification_run", parent_run_id)
            if parent.finding_id != finding_id or parent.state == RunState.RUNNING:
                raise ValueError("Retest parent must be a completed run for the same finding")
            finding = await self._finding(uow, workspace_id, finding_id)
            finding = finding.request_retest("Retest requested for a new target build or remediation", now)
            run = VerificationRun.start(
                finding.engagement_id,
                finding.id,
                target_build,
                parent_run_id=parent_run_id,
                created_at=now,
            )
            await uow.findings.save(workspace_id, finding, finding.version - 1)
            await uow.verification_runs.add(workspace_id, run)
            await self._event(uow, workspace_id, run, "verification.retest_started", actor, correlation_id)
            await uow.commit()
        return run

    async def complete(
        self,
        workspace_id: WorkspaceId,
        run_id: VerificationId,
        expected_run_version: int,
        profile: VerificationProfile,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> VerificationResult:
        async with self._uow_factory() as uow:
            run = await self._run(uow, workspace_id, run_id)
            finding = await self._finding(uow, workspace_id, run.finding_id)
            engagement = await self._engagement(uow, workspace_id, finding.engagement_id)
            evidence = await self._evidence(uow, workspace_id, finding)
            all_evidence = await uow.evidence.list(workspace_id, finding.engagement_id)
            redactions = {item.redaction_of: item for item in all_evidence if item.redaction_of is not None}
            verifier_evidence = tuple(redactions.get(item.id, item) for item in evidence.values() if item is not None)

        report = await self._validator.validate(
            finding,
            evidence,
            engagement,
            profile,
            expected_target_build=run.target_build,
        )
        verifier_called = report.valid
        if report.valid:
            proposal = await self._verifier.verify(
                VerificationContext(
                    finding_id=finding.id,
                    vulnerability_class=finding.vulnerability_class,
                    asset_ids=finding.asset_ids,
                    evidence=verifier_evidence,
                    profile=profile,
                )
            )
        else:
            proposal = VerifierProposal(verdict=Verdict.INCONCLUSIVE, notes=report.reasons)

        now = self._clock.now()
        async with self._uow_factory() as uow:
            current_run = await self._run(uow, workspace_id, run_id)
            current_finding = await self._finding(uow, workspace_id, finding.id)
            if current_run.state != RunState.RUNNING:
                raise ValueError("Verification run is already completed")
            if proposal.verdict == Verdict.CONFIRMED:
                notes = proposal.notes or ("Independent verifier accepted the evidence",)
                current_finding = current_finding.confirm(current_finding.evidence, "; ".join(notes), now)
                run_state = RunState.CONFIRMED
            elif proposal.verdict == Verdict.REJECTED:
                notes = proposal.notes or ("Independent verifier rejected the candidate",)
                current_finding = current_finding.reject("; ".join(notes), now)
                run_state = RunState.REJECTED
            else:
                notes = proposal.notes or ("Verification was inconclusive",)
                current_finding = current_finding.inconclusive("; ".join(notes), now)
                run_state = RunState.INCONCLUSIVE
            current_run = current_run.complete(run_state, notes, now)
            await uow.findings.save(workspace_id, current_finding, finding.version)
            await uow.verification_runs.save(workspace_id, current_run, expected_run_version)
            proven_goal_ids: tuple[GoalId, ...] = ()
            if proposal.verdict == Verdict.CONFIRMED and current_finding.goal_ids:
                known_goals = {goal.id for goal in engagement.goals}
                if not set(current_finding.goal_ids).issubset(known_goals):
                    raise ValueError("Finding references an unknown engagement goal")
                states = await uow.planning.list(workspace_id, finding.engagement_id)
                if len(states) > 1:
                    raise ValueError("Engagement must have only one planning state")
                planning = states[0] if states else PlanningState.create(finding.engagement_id, created_at=now)
                for goal_id in current_finding.goal_ids:
                    planning = planning.record_goal_proof(
                        goal_id,
                        tuple(item.evidence_id for item in current_finding.evidence),
                        now,
                    )
                if states:
                    await uow.planning.save(workspace_id, planning, states[0].version)
                else:
                    await uow.planning.add(workspace_id, planning)
                proven_goal_ids = current_finding.goal_ids
            await self._event(
                uow,
                workspace_id,
                current_run,
                "verification.completed",
                actor,
                correlation_id,
                proven_goal_ids=proven_goal_ids,
            )
            await uow.commit()
        return VerificationResult(
            finding=current_finding,
            run=current_run,
            report=report,
            verifier_called=verifier_called,
        )

    async def _finding(self, uow: UnitOfWork, workspace_id: WorkspaceId, finding_id: FindingId) -> Finding:
        finding = await uow.findings.get(workspace_id, finding_id)
        if finding is None:
            raise AggregateNotFound("finding", finding_id)
        return finding

    async def _run(self, uow: UnitOfWork, workspace_id: WorkspaceId, run_id: VerificationId) -> VerificationRun:
        run = await uow.verification_runs.get(workspace_id, run_id)
        if run is None:
            raise AggregateNotFound("verification_run", run_id)
        return run

    async def _engagement(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
    ) -> Engagement:
        engagement = await uow.engagements.get(workspace_id, engagement_id)
        if engagement is None:
            raise AggregateNotFound("engagement", engagement_id)
        return engagement

    async def _evidence(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        finding: Finding,
    ) -> dict[EvidenceId, Evidence | None]:
        return {use.evidence_id: await uow.evidence.get(workspace_id, use.evidence_id) for use in finding.evidence}

    async def _target_build(self, uow: UnitOfWork, workspace_id: WorkspaceId, finding: Finding) -> str:
        evidence = await self._evidence(uow, workspace_id, finding)
        builds = {item.target_build for item in evidence.values() if item is not None}
        if len(builds) != 1 or "unknown" in builds:
            raise ValueError("Validation requires one known target build across finding evidence")
        return builds.pop()

    async def _event(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        run: VerificationRun,
        event_type: str,
        actor: str,
        correlation_id: UUID,
        proven_goal_ids: tuple[GoalId, ...] = (),
    ) -> None:
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type=event_type,
                schema_version=1,
                occurred_at=self._clock.now(),
                workspace_id=workspace_id,
                engagement_id=run.engagement_id,
                aggregate_type="verification_run",
                aggregate_id=run.id,
                aggregate_version=run.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "finding_id": str(run.finding_id),
                    "state": run.state.value,
                    "proven_goal_ids": [str(item) for item in proven_goal_ids],
                },
            ),
        )
