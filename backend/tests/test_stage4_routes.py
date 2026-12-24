"""Executable route authorization inventory frozen alongside FRONTEND_CONTRACT_V2.json."""
import httpx
import pytest
from backend.app.api import admin_routes, auth_routes, billing_routes, projects_routes, runs_routes
from backend.app.main import create_app
from fastapi.routing import APIRoute

ROUTES = {
    "GET /api/projects": "get_current_auth",
    "POST /api/projects": "require_workspace_manager",
    "GET /api/projects/{project_id}": "get_current_auth",
    "POST /api/projects/{project_id}/environments": "require_workspace_manager",
    "POST /api/environments/{env_id}/verify/init": "require_workspace_manager",
    "POST /api/environments/{env_id}/verify/check": "require_workspace_manager",
    "DELETE /api/environments/{env_id}/verification": "require_workspace_manager",
    "POST /api/environments/{env_id}/sandbox-attest": "require_workspace_manager",
    "POST /api/environments/{env_id}/load-authorizations": "require_workspace_manager",
    "GET /api/environments/{env_id}/credentials": "get_current_auth",
    "POST /api/environments/{env_id}/credentials": "require_workspace_manager",
    "DELETE /api/environments/{env_id}/credentials/{cred_id}": "require_workspace_manager",
    "GET /api/projects/{project_id}/schedules": "get_current_auth",
    "POST /api/projects/{project_id}/schedules": "require_workspace_manager",
    "GET /api/projects/{project_id}/webhooks": "get_current_auth",
    "POST /api/projects/{project_id}/webhooks": "require_workspace_manager",
    "DELETE /api/projects/{project_id}/webhooks/{hook_id}": "require_workspace_manager",
    "PATCH /api/settings/organization": "require_workspace_manager",
    "GET /api/auth/providers": "custom",
    "GET /api/auth/google/start": "custom",
    "GET /api/auth/google/callback": "custom",
    "POST /api/auth/whop/connect": "get_current_auth",
    "GET /api/auth/whop/callback": "get_current_auth",
    "POST /api/auth/whop/marketplace-session": "custom",
    "POST /api/auth/test-session": "custom",
    "GET /api/auth/me": "get_current_auth",
    "POST /api/auth/logout": "custom",
    "POST /api/auth/run-token": "require_workspace_manager",
    "DELETE /api/auth/account": "get_current_auth",
    "GET /api/billing/plans": "custom",
    "GET /api/billing/summary": "require_workspace_manager",
    "POST /api/billing/checkout": "require_workspace_manager",
    "POST /api/billing/cancel/{subscription_id}": "require_workspace_manager",
    "POST /api/webhooks/whop": "custom",
    "POST /api/runs/estimate": "require_workspace_manager",
    "POST /api/runs": "require_workspace_manager",
    "GET /api/runs": "get_current_auth",
    "GET /api/runs/{run_id}": "get_current_auth",
    "POST /api/runs/{run_id}/cancel": "require_workspace_manager",
    "GET /api/runs/{run_id}/events": "get_current_auth",
    "GET /api/runs/{run_id}/agents/{session_id}": "get_current_auth",
    "POST /api/runs/{run_id}/agents/{session_id}/interview": "get_current_auth",
    "PATCH /api/runs/{run_id}/findings/{finding_id}": "get_current_auth",
    "GET /api/runs/{run_id}/artifacts/{sha256}": "get_current_auth",
    "GET /api/runs/{run_id}/export/{fmt}": "get_current_auth",
    "POST /api/runs/{run_id}/load": "require_workspace_manager",
    "POST /api/runs/{run_id}/load/abort": "require_workspace_manager",
    "POST /api/runs/{run_id}/human-companion": "require_workspace_manager",
    "GET /api/public/companion/{share_token}": "get_current_auth",
    "POST /api/public/companion/{share_token}/submit": "get_current_auth",
    "GET /api/admin/billing/pending": "require_admin",
    "GET /api/admin/overview": "require_admin",
    "POST /api/admin/jobs/{job_id}/retry": "require_admin",
    "POST /api/admin/runs/{run_id}/emergency-kill": "require_admin"
}
ROUTERS = [module.router for module in (admin_routes, auth_routes, billing_routes, projects_routes, runs_routes)]


def test_authorization_inventory():
    actual = {}
    for router in ROUTERS:
        for endpoint in router.routes:
            assert isinstance(endpoint, APIRoute)
            for method in endpoint.methods:
                key = f"{method} {endpoint.path}"
                assert key not in actual
                checks = [d.call.__name__ for d in endpoint.dependant.dependencies if d.call.__name__ in
                          {"get_current_auth", "require_admin", "require_workspace_manager"}]
                actual[key] = checks[0] if checks else "custom"
    assert actual == ROUTES


@pytest.mark.asyncio
async def test_protected_routes_reject_unauthenticated_clients():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as client:
        for request, gate in ROUTES.items():
            if gate == "custom":
                continue
            method, path = request.split()
            response = await client.request(method, path, json={})
            assert response.status_code == 401, request
            assert response.headers.get("x-content-type-options") == "nosniff"
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
