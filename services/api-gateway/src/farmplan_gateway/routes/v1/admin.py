"""Administration: user roles and instance settings.

The bearer token is forwarded to Identity, which verifies it and requires the `admin`
role from its own storage; the Gateway does not make the authorization decision.
"""

from typing import Literal

from fastapi import Depends, Query
from starlette.concurrency import run_in_threadpool


def register(app, deps):
    def settings_payload(result):
        return {"publicRegistrationEnabled": result.public_registration_enabled,
                "setupCompletedAt": result.setup_completed_at, "updatedAt": result.updated_at}

    async def list_users(token=Depends(deps.access_token), pageSize: int = Query(0, ge=0, le=200),
                         pageToken: str = Query("", max_length=700), q: str = Query("", max_length=120),
                         role: Literal["", "user", "moderator", "admin"] = ""):
        result = await run_in_threadpool(deps.identity_client.ListUsers, deps.identity_pb2.ListUsersRequest(
            access_token=token, page_size=pageSize, page_token=pageToken, query=q, role=role), timeout=10)
        return {"data": [deps.profile_payload(user) for user in result.users],
                "pagination": {"nextPageToken": result.next_page_token, "hasMore": bool(result.next_page_token)}}

    async def set_role(user_id: str, request, token=Depends(deps.access_token)):
        result = await run_in_threadpool(deps.identity_client.SetUserRole, deps.identity_pb2.SetUserRoleRequest(
            access_token=token, user_id=user_id, role=request.role), timeout=10)
        return deps.profile_payload(result)

    async def get_settings(token=Depends(deps.access_token)):
        return settings_payload(await run_in_threadpool(
            deps.identity_client.GetInstanceSettings,
            deps.identity_pb2.GetInstanceSettingsRequest(access_token=token), timeout=10))

    async def update_settings(request, token=Depends(deps.access_token)):
        message = deps.identity_pb2.UpdateInstanceSettingsRequest(access_token=token)
        if request.publicRegistrationEnabled is not None:
            message.public_registration_enabled = request.publicRegistrationEnabled
        return settings_payload(await run_in_threadpool(deps.identity_client.UpdateInstanceSettings, message,
                                                        timeout=10))

    set_role.__annotations__["request"] = deps.RoleUpdateRequest
    update_settings.__annotations__["request"] = deps.InstanceSettingsUpdate
    app.add_api_route("/api/v1/admin/users", list_users, methods=["GET"], tags=["administration"],
                      summary="List users (admin)")
    app.add_api_route("/api/v1/admin/users/{user_id}/role", set_role, methods=["PUT"],
                      response_model=deps.UserResponse, tags=["administration"], summary="Change a user's role (admin)")
    app.add_api_route("/api/v1/admin/settings", get_settings, methods=["GET"],
                      response_model=deps.InstanceSettingsResponse, tags=["administration"],
                      summary="Instance settings (admin)")
    app.add_api_route("/api/v1/admin/settings", update_settings, methods=["PATCH"],
                      response_model=deps.InstanceSettingsResponse, tags=["administration"],
                      summary="Update instance settings, e.g. public registration (admin)")
