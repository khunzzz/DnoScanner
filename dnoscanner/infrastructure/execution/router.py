from __future__ import annotations

from dnoscanner.domain.execution import Action
from dnoscanner.ports.execution import ActionExecutor, ExecutionContext, ExecutorOutcome, ExecutorResult


class RoutedActionExecutor:
    def __init__(self, executors: dict[str, ActionExecutor]) -> None:
        if not executors:
            raise ValueError("At least one action executor is required")
        self._executors = executors

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        for prefix, executor in sorted(self._executors.items(), key=lambda item: len(item[0]), reverse=True):
            if action.spec.kind.startswith(prefix):
                return await executor.execute(action, attempt, context)
        return ExecutorResult(
            outcome=ExecutorOutcome.FAILED,
            reason=f"No executor for action kind {action.spec.kind}",
        )
