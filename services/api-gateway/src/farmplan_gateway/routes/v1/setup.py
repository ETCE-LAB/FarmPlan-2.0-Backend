"""First-start setup: the GUI creates the first administrator through these routes.

Identity owns the setup state and enforces that setup happens exactly once; the Gateway
only transports it. After setup, users register themselves while public registration is
enabled, and administrators manage roles through `/api/v1/admin`.
"""

from fastapi import Depends, Response
from starlette.concurrency import run_in_threadpool


def register(app, deps):
    async def setup_status(response: Response):
        result = await run_in_threadpool(deps.identity_client.GetSetupStatus,
                                         deps.identity_pb2.GetSetupStatusRequest(), timeout=5)
        response.headers["Cache-Control"] = "no-store"
        return {"setupRequired": result.setup_required, "setupTokenRequired": result.setup_token_required,
                "publicRegistrationEnabled": result.public_registration_enabled}

    async def complete_setup(request, response: Response):
        result = await run_in_threadpool(deps.identity_client.CompleteSetup, deps.identity_pb2.CompleteSetupRequest(
            email=request.email, password=request.password, display_name=request.display_name,
            public_registration_enabled=request.publicRegistrationEnabled, setup_token=request.setupToken), timeout=10)
        return deps.auth_payload(result, response)

    complete_setup.__annotations__["request"] = deps.SetupRequest
    app.add_api_route("/api/v1/setup", setup_status, methods=["GET"], response_model=deps.SetupStatusResponse,
                      tags=["setup"], summary="First-start setup status")
    app.add_api_route("/api/v1/setup", complete_setup, methods=["POST"], status_code=201,
                      response_model=deps.AuthResponse, dependencies=[Depends(deps.cookie_origin)], tags=["setup"],
                      summary="Create the first administrator (only while setup is required)")
