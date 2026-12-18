from __future__ import annotations

from dnoscanner.config import ProviderConfig
from dnoscanner.ports.clock import Clock

from .pydantic_ai import PydanticAIPlanner


def create_planner(config: ProviderConfig, clock: Clock, *, shadow: bool) -> PydanticAIPlanner:
    if not config.enabled:
        raise ValueError("Agent provider is disabled")
    return PydanticAIPlanner(
        config.model,
        clock,
        base_url=config.effective_base_url,
        api_key=config.api_key_value,
        shadow=shadow,
    )
