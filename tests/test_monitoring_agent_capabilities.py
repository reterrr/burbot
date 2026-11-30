"""Capability gates for worker leases and interactive snapshot delivery."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from test_collections_postgres import database as database
from test_collections_postgres import domain as domain
from test_collections_postgres import migrate
from test_monitoring_postgres import OPERATOR, agent, enqueue, operation, prepare, source
from test_monitoring_postgres import claim as claim_job
from test_monitoring_postgres import client as client
from test_monitoring_postgres import minio as minio
from test_snapshot_open_commands import AGENT, COMMANDS, fixture_snapshot, open_command, viewer
from test_snapshot_open_commands import claim as claim_snapshot

from extraction.schemas.common import utc_now
from monitoring.models import MonitoringAgent
from monitoring.security import token_digest
from monitoring.snapshot_commands import available_agents

pytestmark = pytest.mark.asyncio
REGISTER = "/monitoring/agents/register"
CLAIM = "/monitoring/jobs/claim"


async def test_worker_and_viewer_api_permissions(domain, client, minio):
    source_id, request, _ = await fixture_snapshot(domain, client, minio)
    worker_auth, worker_id = await agent(client, source_id)
    viewer_auth, viewer_id = await viewer(client, source_id)
    denied = await client.post(CLAIM, headers=viewer_auth)
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "AGENT_CAPABILITY_REQUIRED"
    assert (
        await client.post("/monitoring/agents/heartbeat", headers=viewer_auth)
    ).status_code == 403
    assert (
        await client.post(
            REGISTER,
            headers=viewer_auth,
            json={
                "name": "Self enrollment",
                "capabilities": ["monitoring.jobs"],
            },
        )
    ).status_code == 401
    for capabilities in ([], ["monitoring.jobs", "snapshot.open"], ["unknown"]):
        response = await client.post(
            REGISTER, headers=OPERATOR, json={"name": "Invalid", "capabilities": capabilities}
        )
        assert response.status_code == 422
    assert (
        await client.post(REGISTER, headers=OPERATOR, json={"name": "Missing"})
    ).status_code == 422

    await enqueue(client, source_id)
    job = await claim_job(client, worker_auth)
    _, completion = await prepare(client, worker_auth, job, b"<p>Evidence</p>", "a" * 64)
    lease = {"leaseId": job["leaseId"]}
    blob = {**lease, "sha256": "a" * 64, "sizeBytes": 12}
    upload = {
        **lease,
        "contentSize": 12,
        "contentHash": "a" * 64,
        "mimeType": "text/html",
    }
    assert (
        await client.get(f"/monitoring/jobs/{job['jobId']}", headers=viewer_auth)
    ).status_code == 403
    for route, payload in (
        ("heartbeat", lease),
        ("uploads", {**upload, "representation": "rendered_dom"}),
        ("archive-uploads", upload),
        ("full-archive/uploads", blob),
        ("full-archive/seal", blob),
        ("full-archive", {**lease, "failure": "upload_failed"}),
        ("complete", completion),
        ("fail", {**lease, "code": "NAVIGATION_FAILED"}),
    ):
        result = await client.post(operation(job, route), headers=viewer_auth, json=payload)
        assert result.status_code == 403, result.text
    assert (await client.get(AGENT + "/viewer", headers=worker_auth)).status_code == 403
    assert (await client.get(AGENT + "/viewer", headers=viewer_auth)).json()["agentId"] == viewer_id
    await claim_snapshot(client, worker_auth, 403)

    # Old agents can retain a historical viewer timestamp after the migration.
    async with domain.factory.begin() as session:
        worker = await session.get(MonitoringAgent, UUID(worker_id))
        worker.snapshot_seen_at = utc_now()
    await claim_snapshot(client, viewer_auth, 204)
    listing = f"/monitoring/sources/{source_id}/snapshot-agents"
    assert [row["agentId"] for row in (await client.get(listing, headers=OPERATOR)).json()] == [
        viewer_id
    ]
    error = await open_command(client, {**request, "targetAgentId": worker_id}, 403)
    assert error["detail"]["code"] == "SNAPSHOT_VIEWER_NOT_AUTHORIZED"

    command = await open_command(client, request)
    assert (await claim_snapshot(client, viewer_auth))["commandId"] == command["commandId"]
    path = f"{AGENT}/{command['commandId']}"
    for suffix in ("artifact", "archive-manifest", "archive-objects/" + "a" * 64):
        assert (await client.get(f"{path}/{suffix}", headers=worker_auth)).status_code == 403
    ack = {"state": "opened"}
    assert (await client.post(f"{path}/ack", json=ack, headers=worker_auth)).status_code == 403
    assert (await client.post(f"{path}/ack", json=ack, headers=viewer_auth)).json()[
        "state"
    ] == "opened"

    pending = await open_command(client, {**request, "requestId": str(uuid4())})
    await client.delete(f"/monitoring/agents/{viewer_id}", headers=OPERATOR)
    await claim_snapshot(client, viewer_auth, 401)
    for route in (CLAIM, AGENT + "/claim"):
        assert (await client.post(route, headers=viewer_auth)).status_code == 401
        assert (
            await client.post(route, headers={"Authorization": "Bearer unknown"})
        ).status_code == 401
    state = await client.get(f"{COMMANDS}/{pending['commandId']}", headers=OPERATOR)
    assert state.json()["state"] == "failed"
    assert state.json()["errorCode"] == "SNAPSHOT_VIEWER_REVOKED"
    assert (await client.get(listing, headers=OPERATOR)).json() == []


@pytest.mark.parametrize("database", ["m106_monitoring_archive_modes"], indirect=True)
async def test_legacy_agents_keep_job_authority_and_revocation(database, domain, client):
    engine, _, schema = database
    worker, revoked = uuid4(), uuid4()
    async with engine.begin() as conn:
        for agent_id, token, active in (
            (worker, "legacy-headless", True),
            (revoked, "old-local", False),
        ):
            await conn.execute(
                text("""
                INSERT INTO monitoring_agents
                  (id, name, token_digest, enabled, trusted, created_at, snapshot_seen_at)
                VALUES (:id, 'Legacy agent', :digest, :active, false, now(), now())
            """),
                {"id": agent_id, "digest": token_digest(token), "active": active},
            )
        await conn.run_sync(lambda sync: migrate(sync, schema, "head"))

    row = await source(domain, client)
    await client.put(
        f"/monitoring/agents/{worker}/sources", headers=OPERATOR, json={"addSourceIds": [row.id]}
    )
    auth = {"Authorization": "Bearer legacy-headless"}
    await enqueue(client, row.id)
    assert (await claim_job(client, auth))["sourceId"] == row.id
    await claim_snapshot(client, auth, 403)
    await claim_snapshot(client, {"Authorization": "Bearer old-local"}, 401)
    async with domain.factory() as session:
        assert not await available_agents(session, row.id)
        worker_row = await session.get(MonitoringAgent, worker)
        revoked_row = await session.get(MonitoringAgent, revoked)
        assert worker_row.enabled and worker_row.capabilities == ["monitoring.jobs"]
        assert not revoked_row.enabled and revoked_row.capabilities == ["monitoring.jobs"]
