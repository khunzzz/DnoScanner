from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from dnoscanner.application.remote import RemoteControlService, RemoteWatchService, RemoteWorkerService
from dnoscanner.contracts.watch import WatchSnapshot
from dnoscanner.contracts.workers import WorkerEnrollmentRequest, WorkerHeartbeatRequest
from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import EngagementId, WorkspaceId
from dnoscanner.domain.security import AuthenticationError, AuthorizationError, Principal
from dnoscanner.domain.worker import WorkerRegistration
from dnoscanner.ports.security import Authenticator


def create_management_app(
    authenticator: Authenticator,
    watch: RemoteWatchService,
    control: RemoteControlService,
    workers: RemoteWorkerService | None = None,
) -> FastAPI:
    app = FastAPI(title="DnoScanner management", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(AuthenticationError)
    async def authentication_error(_request: Request, exc: AuthenticationError) -> JSONResponse:
        return JSONResponse(status_code=401, content={"detail": str(exc)})

    @app.exception_handler(AuthorizationError)
    async def authorization_error(_request: Request, exc: AuthorizationError) -> JSONResponse:
        return JSONResponse(status_code=403, content={"detail": str(exc)})

    async def principal(request: Request) -> Principal:
        authorization = request.headers.get("Authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme != "Bearer" or not token:
            raise AuthenticationError("Bearer token is required")
        return await authenticator.authenticate(token)

    @app.get("/v1/watch/{workspace_id}/{engagement_id}", response_model=WatchSnapshot)
    async def watch_snapshot(
        request: Request,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        after: int = 0,
        limit: int = 200,
    ) -> WatchSnapshot:
        return await watch.poll(
            await principal(request),
            workspace_id,
            engagement_id,
            after=after,
            limit=limit,
        )

    @app.post("/v1/control/{workspace_id}/{engagement_id}/{operation}")
    async def control_workflow(
        request: Request,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        operation: AutonomousControl,
    ) -> dict[str, str]:
        result = await control.control(await principal(request), workspace_id, engagement_id, operation)
        return {"result": result}

    if workers is not None:

        @app.post("/v1/workers/enroll", response_model=WorkerRegistration)
        async def enroll_worker(request: Request, body: WorkerEnrollmentRequest) -> WorkerRegistration:
            return await workers.enroll(
                await principal(request),
                body.name,
                body.workspace_ids,
                body.capabilities,
            )

        @app.post("/v1/workers/{workspace_id}/heartbeat", response_model=WorkerRegistration)
        async def heartbeat_worker(
            request: Request,
            workspace_id: WorkspaceId,
            body: WorkerHeartbeatRequest,
        ) -> WorkerRegistration:
            return await workers.heartbeat(
                await principal(request),
                workspace_id,
                body.worker_id,
                body.expected_version,
            )

    return app
