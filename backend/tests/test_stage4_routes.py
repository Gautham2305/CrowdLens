"""Executable route authorization inventory frozen alongside FRONTEND_CONTRACT_V2.json."""
import httpx
import pytest
from backend.app.api import admin_routes, auth_routes, billing_routes, projects_routes, runs_routes, team_routes
from backend.app.auth.capabilities import CAPABILITIES
from backend.app.main import create_app
from fastapi.routing import APIRoute

ROUTES = {
    "GET /api/public/evidence-key": "custom",
    "GET /api/projects": "get_current_auth",
    "POST /api/projects": "project.manage",
    "GET /api/projects/{project_id}": "get_current_auth",
    "POST /api/projects/{project_id}/environments": "project.manage",
    "POST /api/environments/{env_id}/verify/init": "environment.verify",
    "POST /api/environments/{env_id}/verify/check": "environment.verify",
    "DELETE /api/environments/{env_id}/verification": "environment.verify",
    "POST /api/environments/{env_id}/sandbox-attest": "environment.attest",
    "PUT /api/environments/{env_id}/scope": "environment.scope",
    "POST /api/environments/{env_id}/scope/preview": "project.manage",
    "POST /api/environments/{env_id}/load-authorizations": "load.authorize",
    "DELETE /api/environments/{env_id}/load-authorizations/{grant_id}": "load.dispatch",
    "GET /api/environments/{env_id}/authority": "environment.verify",
    "GET /api/environments/{env_id}/credentials": "get_current_auth",
    "POST /api/environments/{env_id}/credentials": "credential.manage",
    "DELETE /api/environments/{env_id}/credentials/{cred_id}": "credential.manage",
    "GET /api/projects/{project_id}/schedules": "get_current_auth",
    "POST /api/projects/{project_id}/schedules": "schedule.manage",
    "DELETE /api/projects/{project_id}/schedules/{schedule_id}": "schedule.manage",
    "GET /api/projects/{project_id}/webhooks": "get_current_auth",
    "POST /api/projects/{project_id}/webhooks": "webhook.manage",
    "DELETE /api/projects/{project_id}/webhooks/{hook_id}": "webhook.manage",
    "POST /api/projects/{project_id}/webhooks/{hook_id}/rotate": "webhook.manage",
    "GET /api/projects/{project_id}/webhooks/{hook_id}/deliveries": "project.manage",
    "PATCH /api/settings/organization": "workspace.settings",
    "GET /api/team": "member.view",
    "POST /api/team/invitations": "member.manage",
    "DELETE /api/team/invitations/{invitation_id}": "member.manage",
    "PATCH /api/team/members/{member_id}": "member.manage",
    "DELETE /api/team/members/{member_id}": "get_current_auth",
    "POST /api/team/join": "get_current_auth",
    "POST /api/team/open/{workspace_id}": "get_current_auth",
    "GET /api/auth/providers": "custom",
    "GET /api/auth/google/start": "custom",
    "GET /api/auth/google/callback": "custom",
    "POST /api/auth/whop/connect": "account.link",
    "GET /api/auth/whop/callback": "account.link",
    "POST /api/auth/whop/marketplace-session": "custom",
    "POST /api/auth/test-session": "custom",
    "GET /api/auth/me": "get_current_auth",
    "POST /api/auth/logout": "custom",
    "POST /api/auth/run-token": "run.token",
    "DELETE /api/auth/account": "workspace.delete",
    "GET /api/billing/plans": "custom",
    "GET /api/billing/summary": "billing.view",
    "POST /api/billing/checkout": "billing.manage",
    "POST /api/billing/cancel/{subscription_id}": "billing.manage",
    "POST /api/webhooks/whop": "custom",
    "POST /api/runs/estimate": "run.manage",
    "POST /api/runs": "run.manage",
    "GET /api/runs": "get_current_auth",
    "GET /api/runs/{run_id}": "get_current_auth",
    "GET /api/runs/{run_id}/findings": "get_current_auth",
    "GET /api/runs/{run_id}/findings/{finding_id}": "get_current_auth",
    "POST /api/runs/{run_id}/cancel": "run.manage",
    "GET /api/runs/{run_id}/events": "get_current_auth",
    "GET /api/runs/{run_id}/agents/{session_id}": "get_current_auth",
    "POST /api/runs/{run_id}/agents/{session_id}/interview": "persona.interview",
    "GET /api/runs/{run_id}/agents/{session_id}/interview": "get_current_auth",
    "PATCH /api/runs/{run_id}/findings/{finding_id}": "finding.triage",
    "GET /api/runs/{run_id}/artifacts/{sha256}": "get_current_auth",
    "GET /api/runs/{run_id}/export/{fmt}": "get_current_auth",
    "POST /api/runs/{run_id}/load": "load.dispatch",
    "GET /api/runs/{run_id}/exports": "get_current_auth",
    "POST /api/runs/{run_id}/exports/pdf": "report.export",
    "GET /api/billing/checkouts/{checkout_id}": "billing.view",
    "POST /api/runs/{run_id}/load/abort": "load.dispatch",
    "POST /api/runs/{run_id}/human-companion": "companion.manage",
    "GET /api/runs/{run_id}/human-companion": "get_current_auth",
    "DELETE /api/runs/{run_id}/human-companion/{task_id}": "companion.manage",
    # The unguessable, expiring, revocable link is the permission. test_data_lifecycle covers its limits.
    "GET /api/public/companion/{share_token}": "custom",
    "POST /api/public/companion/{share_token}/submit": "custom",
    "GET /api/admin/billing/pending": "require_admin",
    "GET /api/admin/overview": "require_admin",
    "GET /api/admin/alerts": "require_admin",
    "POST /api/admin/billing/reconcile": "require_admin",
    "POST /api/admin/billing/close-event": "require_admin",
    "GET /api/admin/credits/adjustments": "require_admin",
    "POST /api/admin/credits/adjustments": "require_admin",
    "POST /api/admin/credits/adjustments/{adjustment_id}/{decision}": "require_admin",
    "POST /api/admin/jobs/{job_id}/retry": "require_admin",
    "POST /api/admin/runs/{run_id}/emergency-kill": "require_admin"
}
ROUTERS = [module.router for module in (admin_routes, auth_routes, billing_routes, projects_routes, runs_routes, team_routes)]


def test_authorization_inventory():
    actual = {}
    for router in ROUTERS:
        for endpoint in router.routes:
            assert isinstance(endpoint, APIRoute)
            for method in endpoint.methods:
                key = f"{method} {endpoint.path}"
                assert key not in actual
                calls = [d.call for d in endpoint.dependant.dependencies]
                checks = [name for name in (getattr(c, "capability", c.__name__) for c in calls)
                          if name in {"get_current_auth", "require_admin", *CAPABILITIES}]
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
