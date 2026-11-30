"""Drive the real monitoring API and inspect its disposable PostgreSQL/MinIO state."""

import asyncio
import json
import os
import sys
from datetime import timedelta
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select

from business_layer.services.business import BusinessService
from extraction.schemas.common import utc_now
from extraction.schemas.models import FieldObservation
from monitoring.archives import blob_key, manifest_key
from monitoring.models import MonitoringJob
from monitoring.processing import MonitoringProcessor
from monitoring.queue import MonitoringQueue
from monitoring.storage import storage_from_env
from shared.database import engine, session_factory
from sources.schemas.models import Source, SourceCheckSchedule, SourceSnapshot, StoredFile

FIXTURE_URL = "https://example.org/fixture"
EXPECTED = "Rendered by Firefox"


async def request(api, method, path, data=None, *, status=200):
    response = await api.request(method, path, json=data)
    assert response.status_code == status, (path, response.status_code, response.text)
    return response.json() if response.content else None


def tree(source_id, url):
    selector, version = (str(uuid4()) for _ in range(2))
    created = utc_now().isoformat()
    return {
        "selector": {
            "uuid": selector,
            "target": {"objectId": str(source_id), "field": "name"},
            "pageUrl": url,
            "activeVersionUuid": version,
            "createdAt": created,
        },
        "versions": [
            {
                "uuid": version,
                "selectorUuid": selector,
                "status": "active",
                "versionNo": 1,
                "createdAt": created,
                "artifactType": "rendered_dom",
                "recipes": [
                    {
                        "uuid": str(uuid4()),
                        "order": 0,
                        "parts": [
                            {
                                "uuid": str(uuid4()),
                                "order": 0,
                                "extraction": {"type": "text"},
                                "locators": [
                                    {
                                        "uuid": str(uuid4()),
                                        "order": 0,
                                        "kind": "css_path",
                                        "selector": "#notice",
                                    },
                                    {
                                        "uuid": str(uuid4()),
                                        "order": 1,
                                        "kind": "xpath",
                                        "expression": '//*[@id="notice"]',
                                    },
                                    {
                                        "uuid": str(uuid4()),
                                        "order": 2,
                                        "kind": "text_quote",
                                        "quote": {"exact": EXPECTED},
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
    }


async def seed(api):
    urls = {
        "fixture": FIXTURE_URL,
        "retry": "https://example.org/retry",
        "redirect": "https://example.org/blocked-redirect",
        "denied": "https://denied.example.org/forbidden",
    }
    async with session_factory.begin() as session:
        service = BusinessService(session)
        model = await service.entities.create_model(key=uuid4().hex, name="Firefox fixture")
        await service.execute(
            model.id, code="class Project(Entity):\n    name: String(nullable=False)\n"
        )
        field = (await service.entities.resolve_entity(model.id, "Project")).fields[0]
        sources = {key: Source(type="HTML", url=url, state="ACTIVE") for key, url in urls.items()}
        session.add_all(sources.values())
        await session.flush()
        session.add_all(
            [
                SourceCheckSchedule(source_id=source.id, enabled=True, interval_seconds=86_400)
                for source in sources.values()
            ]
        )
    for key, source in sources.items():
        await request(api, "PUT", f"/monitoring/sources/{source.id}/approval", {})
        if key in {"fixture", "retry"}:
            await request(
                api,
                "POST",
                "/extraction/selectors/import",
                {
                    "tree": tree(source.id, source.url),
                    "binding": {"sourceId": source.id, "businessEntityFieldId": field.field_id},
                },
            )
    ids = {key: source.id for key, source in sources.items()}
    agents = {}
    for browser in ("headless", "desktop"):
        agents[browser] = await request(
            api,
            "POST",
            "/monitoring/agents/register",
            {
                "name": "Browser fixture " + browser,
                "sourceIds": list(ids.values()) if browser == "headless" else [ids["fixture"]],
                "capabilities": ["monitoring.jobs" if browser == "headless" else "snapshot.open"],
            },
            status=201,
        )
    return {"sources": ids, "agents": agents}


async def job_state(identity):
    async with session_factory() as session:
        job = await session.get(MonitoringJob, identity)
        return {
            "status": job.status,
            "attempts": job.attempt_count,
            "lease": str(job.lease_id),
            "error": job.error_code,
            "agentId": str(job.agent_id) if job.agent_id else None,
            "hasEvidence": job.completion_json is not None,
        }


def object_bytes(key):
    storage = storage_from_env()
    with storage.reader.get_object(Bucket=storage.bucket, Key=key)["Body"] as body:
        return body.read()


async def finish(identity, mode):
    async with session_factory.begin() as session:
        assert await MonitoringProcessor(session).acquire(identity, "browser-integration")
    async with session_factory.begin() as session:
        assert await MonitoringProcessor(session).process(identity)
    async with session_factory() as session:
        job = await session.get(MonitoringJob, identity)
        snapshot = await session.get(SourceSnapshot, job.source_snapshot_id)
        stored = await session.get(StoredFile, snapshot.file_id)
        html = object_bytes(stored.storage_key)
        data = job.completion_json
        assert job.status == "completed" and job.snapshot_policy["mode"] == mode
        assert data["representation"] == snapshot.representation == "rendered_dom"
        assert data["representationVersion"] == snapshot.representation_version == "firefox-dom-1"
        assert data["structureHashVersion"] == snapshot.structure_hash_version == "dom-shape-1"
        assert data["hashAlgorithm"] == snapshot.hash_algorithm == "sha256"
        assert sha256(html).hexdigest() == data["contentHash"] == snapshot.content_hash
        assert data["structureHash"] == snapshot.structure_hash
        assert (
            EXPECTED.encode() in html and b"<script" not in html and b"fixture-private" not in html
        )
        evaluations = data["evaluations"]
        result = evaluations[0]["result"]
        assert len(evaluations[0]["definitionFingerprint"]) == 64
        assert result["status"] == "success" and result["rawValue"] == EXPECTED
        locators = result["recipeResults"][0]["partResults"][0]["locatorResults"]
        assert [item["status"] for item in locators] == ["success"] * 3
        assert (
            await session.scalar(
                select(func.count())
                .select_from(FieldObservation)
                .where(
                    FieldObservation.extraction_run_id == job.extraction_run_id,
                )
            )
            == 1
        )
        assert not await MonitoringProcessor(session).acquire(identity)
        if mode == "full":
            assert job.archive_result["status"] == "partial", job.archive_result
            manifest_bytes = object_bytes(manifest_key(job))
            assert sha256(manifest_bytes).hexdigest() == job.archive_result["manifestSha256"]
            manifest = json.loads(manifest_bytes)
            assert manifest["archiveVersion"] == "full-resource-1" and manifest["mode"] == "full"
            document = manifest["document"]
            assert (
                sha256(object_bytes(blob_key(document["sha256"]))).hexdigest() == document["sha256"]
            )
            captured = set()
            for resource in manifest["resources"]:
                if resource["status"] != "captured":
                    continue
                content = object_bytes(blob_key(resource["sha256"]))
                assert len(content) == resource["sizeBytes"]
                assert sha256(content).hexdigest() == resource["sha256"]
                captured.add(urlsplit(resource["originalUrl"]).path)
            assert {"/fixture.css", "/letter.woff", "/pixel.png", "/vector.svg"} <= captured, (
                manifest
            )
            assert any(
                item.get("originalUrl", "").endswith("/missing.png") and item["status"] == "missing"
                for item in manifest["resources"]
            )
        else:
            assert job.archive_result is None
        keys = (
            "evaluations",
            "contentHash",
            "structureHash",
            "representation",
            "representationVersion",
            "structureHashVersion",
            "hashAlgorithm",
        )
        return {
            "capture": {**{key: data[key] for key in keys}, "html": html.decode()},
            "snapshotId": snapshot.id,
            "attempts": job.attempt_count,
        }


async def expire(identity, prior_identity, agent_token):
    async with session_factory.begin() as session:
        job = await session.get(MonitoringJob, identity)
        previous = await session.get(MonitoringJob, prior_identity)
        assert job.status == "capturing" and job.attempt_count == 1 and job.completion_json is None
        old_lease = str(job.lease_id)
        # Advance the disposable clock fields and run the production lease sweeper.
        job.lease_expires_at = utc_now() - timedelta(seconds=1)
        await session.flush()
        assert await MonitoringQueue(session).expire_leases() == 1
        assert job.status == "retry_pending" and job.error_code == "LEASE_EXPIRED"
        assert job.available_at > utc_now()
        stale = {**previous.completion_json, "leaseId": old_lease}
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8000",
        trust_env=False,
        headers={
            "Authorization": "Bearer " + agent_token,
        },
    ) as browser:
        await request(
            browser,
            "POST",
            f"/monitoring/jobs/{identity}/uploads",
            {
                "leaseId": old_lease,
                "mimeType": "text/html",
                "representation": "rendered_dom",
                "contentSize": 12,
                "contentHash": "a" * 64,
            },
            status=409,
        )
        await request(browser, "POST", f"/monitoring/jobs/{identity}/complete", stale, status=409)
    async with session_factory.begin() as session:
        job = await session.get(MonitoringJob, identity)
        job.available_at = utc_now() - timedelta(seconds=1)
    return old_lease


async def main(action, *args):
    assert engine.url.database == "burbot_browser_fixture"
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:8000",
        trust_env=False,
        headers={
            "Authorization": "Bearer " + os.environ["MONITORING_ADMIN_TOKEN"],
        },
    ) as api:
        if action == "seed":
            return await seed(api)
        if action == "roles":
            workers = json.load(sys.stdin)
            for role, path in (
                ("headless", "/monitoring/agents/snapshot-commands/claim"),
                ("desktop", "/monitoring/jobs/claim"),
            ):
                response = await api.post(
                    path, headers={"Authorization": "Bearer " + workers[role]["agentToken"]}
                )
                assert response.status_code == 403
                assert response.json()["detail"]["code"] == "AGENT_CAPABILITY_REQUIRED"
            return True
        if action == "request":
            method, path = args
            data = json.load(sys.stdin)
            return await request(api, method, path, data)
        if action == "state":
            return await job_state(UUID(args[0]))
        if action == "finish":
            return await finish(UUID(args[0]), args[1])
        if action == "expire":
            return await expire(UUID(args[0]), UUID(args[1]), json.load(sys.stdin))
        raise ValueError(action)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main(*sys.argv[1:]))))
