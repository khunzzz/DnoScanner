from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.planning import PlanningService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.workflows import (
    AutonomousRoundResult,
    AutonomousWorkflowInput,
    IntentCompletion,
    IntentWorkflowInput,
)
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.execution import Action
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.ports.clock import Clock


class AutonomousService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        planning: PlanningService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._planning = planning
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
        return AutonomousRoundResult(
            status=result.decision.status,
            submissions=submissions,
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
                        payload={"state": updated.state.value},
                    ),
                )
            await uow.commit()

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
            requires_approval=intent.action.side_effecting,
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
