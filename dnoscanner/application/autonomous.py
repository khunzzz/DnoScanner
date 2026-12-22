from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from uuid import UUID, uuid4

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.planning import PlanningService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.application.verification import VerificationService
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.workflows import (
    AutonomousRoundResult,
    AutonomousWorkflowInput,
    IntentCompletion,
    IntentWorkflowInput,
    VerificationWorkflowInput,
)
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.execution import Action
from dnoscanner.domain.finding import FindingLifecycle
from dnoscanner.domain.ids import FindingId
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.domain.verification import RunState, VerificationProfile
from dnoscanner.ports.clock import Clock


class AutonomousService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        planning: PlanningService,
        verification: VerificationService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._planning = planning
        self._verification = verification
        self._clock = clock

    async def round(
        self,
        input: AutonomousWorkflowInput,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> AutonomousRoundResult:
        result = await self._planning.run_round(
            input.workspace_id,
            input.engagement_id,
            budget_id=input.budget_id,
            actor=actor,
            correlation_id=correlation_id,
        )
        async with self._uow_factory() as uow:
            budget = await self._budget(uow, input)
            submissions = tuple(
                [await self._submission(uow, input, budget, intent_id) for intent_id in result.accepted_intent_ids]
            )
            await uow.commit()
        verifications = await self._verification_submissions(input)
        return AutonomousRoundResult(
            status=result.decision.status,
            submissions=submissions,
            verifications=verifications,
            planner_called=result.planner_called,
            state_hash=result.state_hash,
            reason=result.decision.reason,
        )

    async def complete_intents(
        self,
        input: AutonomousWorkflowInput,
        completions: tuple[IntentCompletion, ...],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            for completion in completions:
                intent = await uow.intents.get(input.workspace_id, completion.intent_id)
                if intent is None:
                    raise AggregateNotFound("intent", completion.intent_id)
                if intent.terminal:
                    continue
                updated = intent.lease("autonomous", now + timedelta(hours=1), now).dispatch("autonomous", now)
                if completion.state == ExecutionState.SUCCEEDED:
                    updated = updated.complete("autonomous", now)
                else:
                    updated = updated.fail("autonomous", completion.state.value, now)
                await uow.intents.save(input.workspace_id, updated, intent.version)
                await uow.events.append(
                    input.workspace_id,
                    EventEnvelope.create(
                        event_type="intent.completed",
                        schema_version=1,
                        occurred_at=now,
                        workspace_id=input.workspace_id,
                        engagement_id=input.engagement_id,
                        aggregate_type="intent",
                        aggregate_id=intent.id,
                        aggregate_version=updated.version,
                        actor=actor,
                        correlation_id=correlation_id,
                        payload={
                            "state": updated.state.value,
                            "reason": updated.close_reason,
                            "action_kind": intent.action.kind,
                            "target": intent.action.target,
                        },
                    ),
                )
            await uow.commit()

    async def _verification_submissions(
        self,
        input: AutonomousWorkflowInput,
    ) -> tuple[VerificationWorkflowInput, ...]:
        async with self._uow_factory() as uow:
            findings = await uow.findings.list(input.workspace_id, input.engagement_id)
            runs = await uow.verification_runs.list(input.workspace_id, input.engagement_id)
            await uow.commit()
        result = []
        for finding in findings:
            if finding.lifecycle == FindingLifecycle.CANDIDATE:
                result.append(await self._verification_submission(input, finding.id))
                continue
            if finding.lifecycle != FindingLifecycle.VALIDATING:
                continue
            active = [run for run in runs if run.finding_id == finding.id and run.state == RunState.RUNNING]
            if active:
                run = max(active, key=lambda item: item.created_at)
                result.append(
                    VerificationWorkflowInput(
                        workspace_id=input.workspace_id,
                        run_id=run.id,
                        expected_run_version=run.version,
                        profile=VerificationProfile("generic", 1),
                        actor="autonomous-verifier",
                    )
                )
        return tuple(result)

    async def _verification_submission(
        self,
        input: AutonomousWorkflowInput,
        finding_id: FindingId,
    ) -> VerificationWorkflowInput:
        run = await self._verification.start_validation(
            input.workspace_id,
            finding_id,
            actor="autonomous-verifier",
            correlation_id=uuid4(),
        )
        return VerificationWorkflowInput(
            workspace_id=input.workspace_id,
            run_id=run.id,
            expected_run_version=run.version,
            profile=VerificationProfile("generic", 1),
            actor="autonomous-verifier",
        )

    async def _submission(
        self,
        uow: UnitOfWork,
        input: AutonomousWorkflowInput,
        budget: BudgetAccount | None,
        intent_id: UUID,
    ) -> IntentWorkflowInput:
        if budget is None:
            raise ValueError("Autonomous execution requires a budget")
        intent = await uow.intents.get(input.workspace_id, intent_id)
        if intent is None:
            raise AggregateNotFound("intent", intent_id)
        action = Action.create(
            input.engagement_id,
            intent.id,
            intent.action,
            idempotency_key=f"autonomous:{intent.id}",
            created_at=self._clock.now(),
        )
        origin = (
            Origin.parse(intent.action.target) if intent.action.target.startswith(("http://", "https://")) else None
        )
        return IntentWorkflowInput(
            workspace_id=input.workspace_id,
            engagement_id=input.engagement_id,
            action=action,
            budget_id=budget.id,
            budget_version=budget.version,
            estimate=Usage(actions=1, side_effects=int(intent.action.side_effecting)),
            origin=origin,
            requires_approval=(
                intent.action.side_effecting or intent.action.parameters.get("noise_profile") == "aggressive"
            ),
            actor="autonomous-planner",
        )

    async def _budget(
        self,
        uow: UnitOfWork,
        input: AutonomousWorkflowInput,
    ) -> BudgetAccount | None:
        if input.budget_id is not None:
            return await uow.budgets.get(input.workspace_id, input.budget_id)
        budgets = await uow.budgets.list(input.workspace_id, input.engagement_id)
        return budgets[0] if len(budgets) == 1 else None
