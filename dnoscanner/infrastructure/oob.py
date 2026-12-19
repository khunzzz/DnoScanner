from __future__ import annotations

from fastapi import FastAPI, Request

from dnoscanner.application.oob import OOBService
from dnoscanner.domain.ids import OOBInteractionId, WorkspaceId

MAX_OOB_BODY_BYTES = 1_000_000


def create_oob_app(service: OOBService) -> FastAPI:
    app = FastAPI(title="DnoScanner OOB", docs_url=None, redoc_url=None, openapi_url=None)

    @app.api_route(
        "/v1/oob/{workspace_id}/{interaction_id}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    )
    async def receive(request: Request, workspace_id: WorkspaceId, interaction_id: OOBInteractionId) -> dict[str, str]:
        chunks = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_OOB_BODY_BYTES:
                raise ValueError("OOB callback body exceeds 1000000 bytes")
            chunks.append(chunk)
        interaction = await service.record(
            workspace_id,
            interaction_id,
            b"".join(chunks),
            source=request.client.host if request.client is not None else "unknown",
            actor="oob-receiver",
            correlation_id=interaction_id,
        )
        return {"interaction_id": str(interaction.id), "status": interaction.status.value}

    return app
