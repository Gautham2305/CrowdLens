from html import escape

import pytest
from backend.app.api import runs_routes
from backend.tests.test_run_admission_integration import workspaces  # noqa: F401


@pytest.mark.asyncio
async def test_untrusted_title_stays_escaped_in_download(workspaces, monkeypatch):
    client, [(_, _, environment, headers), _] = workspaces
    admitted = await client.post("/api/runs", json={"environment_id": str(environment), "agent_count": 1},
                                 headers=headers)
    identifier = admitted.json()["id"]
    title = '<img src="invalid" alt="Synthetic & untrusted title">'
    original = runs_routes._run_detail

    async def seeded(*args):
        detail = await original(*args)
        detail["status"] = "completed"
        detail["findings"] = [dict(title=title, summary="sample", category="functional", severity="unrated",
                                   provenance="observed", contract_version=2, disposition="unconfirmed_candidate",
                                   evidence_refs=[], metrics={})]
        return detail

    monkeypatch.setattr(runs_routes, "_run_detail", seeded)
    response = await client.get(f"/api/runs/{identifier}/export/html", headers=headers)
    assert response.status_code == 200
    assert title not in response.text and escape(title) in response.text
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-security-policy"].startswith("sandbox; default-src 'none'")
    assert response.headers["x-content-type-options"] == "nosniff"
