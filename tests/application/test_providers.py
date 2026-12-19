from __future__ import annotations

import pytest

from dnoscanner.application.providers import probe_provider
from dnoscanner.config import ProviderConfig
from dnoscanner.ports.agents import PlannerFailureKind, PlannerProposal


class FakeRuntime:
    def __init__(self, failure: PlannerFailureKind | None = None) -> None:
        self.failure = failure
        self.prompt = ""

    async def plan(self, context) -> PlannerProposal:
        self.prompt = context.render_prompt()
        return PlannerProposal(failure=self.failure)


@pytest.mark.asyncio
async def test_provider_probe_uses_empty_target_free_prompt() -> None:
    runtime = FakeRuntime()
    config = ProviderConfig(enabled=True, model="local-test")

    result = await probe_provider(runtime, config)

    assert result.success is True
    assert result.probe_executed
    assert not result.remote_data_allowed
    assert "empty proposal" in runtime.prompt


@pytest.mark.asyncio
async def test_provider_probe_preserves_typed_failure() -> None:
    result = await probe_provider(FakeRuntime(PlannerFailureKind.TIMEOUT), ProviderConfig(enabled=True, model="test"))

    assert result.success is False
    assert result.failure == "timeout"
