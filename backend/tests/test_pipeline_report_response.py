"""The run report's ``text/html`` response cannot run with the application's origin.

The run page fetches the report as text (bearer authenticated) and renders it in an opaque-origin
``srcDoc`` iframe with ``sandbox="allow-scripts"``; that is unchanged. The response itself is HTML
the backend does not sanitize, so it is contained on its own: it carries the global policy plus the
CSP ``sandbox`` directive, which gives a document opened from it an opaque origin with no script
execution. A text fetch ignores the header, so the run page is unaffected. Without a bearer token
the route answers 401 and no report at all.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio

from app.middleware.security_headers import _CSP
from app.models.experiment import Experiment
from app.models.pipeline_run import PipelineRun

pytestmark = pytest.mark.asyncio

UNTRUSTED = "<html><body><script>fetch('/api/users/me')</script>report</body></html>"


def _directives(csp: str) -> set[str]:
    return {part.strip() for part in csp.split(";") if part.strip()}


@pytest_asyncio.fixture
async def run_id(session, admin_user):
    exp = Experiment(organization_id=admin_user.organization_id, name="Report Exp", status="processing")
    session.add(exp)
    await session.flush()
    run = PipelineRun(
        organization_id=admin_user.organization_id,
        experiment_id=exp.id,
        pipeline_name="nf-core/rnaseq",
        status="completed",
        compute_job_ref="bioaf-pipeline-3-1765700000",
        k8s_job_name="bioaf-pipeline-3-1765700000",
    )
    session.add(run)
    await session.flush()
    await session.commit()
    return run.id


async def test_the_report_response_is_sandboxed_and_keeps_the_global_policy(client, admin_token, run_id):
    with patch(
        "app.services.pipeline_monitor_service.PipelineMonitorService.report_for_run",
        AsyncMock(return_value=UNTRUSTED),
    ):
        resp = await client.get(
            f"/api/pipeline-runs/{run_id}/report", headers={"Authorization": f"Bearer {admin_token}"}
        )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert resp.text == UNTRUSTED  # the run page receives exactly what it did before
    csp = _directives(resp.headers["Content-Security-Policy"])
    assert "sandbox" in csp
    assert _directives(_CSP) <= csp  # nothing in the global policy is relaxed
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"


async def test_an_empty_report_is_sandboxed_too(client, admin_token, run_id):
    with patch(
        "app.services.pipeline_monitor_service.PipelineMonitorService.report_for_run", AsyncMock(return_value="")
    ):
        resp = await client.get(
            f"/api/pipeline-runs/{run_id}/report", headers={"Authorization": f"Bearer {admin_token}"}
        )
    assert (resp.status_code, resp.text) == (200, "")
    assert "sandbox" in _directives(resp.headers["Content-Security-Policy"])


async def test_an_ordinary_navigation_without_a_bearer_token_gets_401_and_no_report(client, run_id):
    resp = await client.get(f"/api/pipeline-runs/{run_id}/report", headers={"Accept": "text/html"})
    assert resp.status_code == 401
    assert "report" not in resp.text


async def test_other_responses_keep_the_global_policy_without_sandbox(client):
    resp = await client.get("/api/health/")
    assert _directives(resp.headers["Content-Security-Policy"]) == _directives(_CSP)


async def test_a_route_cannot_weaken_the_global_policy_through_its_own_header(client):
    """Only the exact sandboxed policy is honoured; any other route-set value is replaced."""
    from fastapi import FastAPI
    from fastapi.responses import PlainTextResponse
    from httpx import ASGITransport, AsyncClient

    from app.middleware.security_headers import SecurityHeadersMiddleware

    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/weak")
    async def weak():
        return PlainTextResponse("x", headers={"Content-Security-Policy": "default-src *"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/weak")
    assert _directives(resp.headers["Content-Security-Policy"]) == _directives(_CSP)
