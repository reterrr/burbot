"""Exercise Studio against actual Business Layer, monitoring and task rows."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from test_collections_postgres import database as database
from test_monitoring_postgres import (
    OPERATOR,
    add_tree,
    agent,
    monitor,
    monitoring_app,
    verify_live_studio,
)
from test_monitoring_postgres import client as client
from test_monitoring_postgres import minio as minio
from test_monitoring_presentation import domain as domain
from test_selector_tree import css, part, recipe, tree

from business_layer.api.routes import router as business_router
from monitoring.business_context import business_contexts
from monitoring.check_display import check_display
from monitoring.models import MonitoringJob, MonitoringSource
from monitoring.review import safe_diagnostics
from sources.schemas.models import Source
from tasks.api.dto import TaskCreateRequest, TaskStatusChangeRequest
from tasks.exceptions.exceptions import TaskConflict
from tasks.services.task import TasksService

pytestmark = pytest.mark.asyncio

PROGRAM = """
class Geography(Entity):
    name: String()

class Operator(Entity):
    name: String()
    area: Reference("Geography", label="Obszar")

class Recruitment(Entity):
    name: String()
    partners: List(Reference("Operator"))

class Grant(Entity):
    name: String()
    code: String()
    round: Reference("Recruitment", label="Recruitment")
    pages: List(Source())
"""


async def test_arleg_shared_evidence_paths_and_task_decision(domain, client, minio, database):
    model = await domain.call(
        lambda s: s.entities.create_model(key=uuid4().hex, name="Grant programme")
    )
    await domain.call(lambda s: s.execute(model.id, code=PROGRAM))

    async def create(kind, **values):
        ent = await domain.call(lambda s: s.entities.resolve_entity(model.id, kind))
        keys = {f.key: f.field_id for f in ent.fields}
        created = await domain.call(
            lambda s: s.data.create_object(ent.entity_id, {keys[k]: v for k, v in values.items()})
        )
        return await domain.call(lambda s: s.data.get_object(created.object_id))

    async with domain.factory.begin() as s:
        src = Source(type="HTML", state="ACTIVE", url="https://arleg.eu/projekty/74a/")
        unrelated = Source(type="HTML", state="ACTIVE", url="https://arleg.eu/unrelated/")
        s.add_all([src, unrelated])
        await s.flush()
        for row in (src, unrelated):
            s.add(MonitoringSource(source_id=row.id, url=row.url, origins=["https://arleg.eu"]))

    geo = await create("Geography", name="powiat zgorzelecki")
    operator = await create("Operator", name="ARLEG S.A.", area=geo.id)
    recruitment = await create("Recruitment", name="Nabór R16", partners=[operator.id])
    grant = await create(
        "Grant",
        name="Dotacje na usługi rozwojowe",
        code="BUR-R16",
        round=recruitment.id,
        pages=[src.id],
    )
    another = await create("Grant", name="Second programme", round=recruitment.id)
    area = next(f for f in operator.fields if f.value == geo.id and type(f.value) is int)
    await add_tree(client, domain, src.id, area, tree(recipe(part(css("#area")))))
    headers, _ = await agent(client, src.id)
    previous = await monitor(
        client, domain, headers, src.id, b'<p id="area">Original geography evidence</p>'
    )
    now = await monitor(
        client, domain, headers, src.id, b'<p id="area">Observed county paragraph</p>'
    )
    payload = (await client.get(f"/monitoring/sources/{src.id}/review", headers=OPERATOR)).json()
    assert {obj["id"] for obj in payload["associatedObjects"]} == {grant.id, operator.id}
    field = payload["fields"][0]
    assert field["businessField"]["name"] == "Obszar"
    assert field["canonicalDisplay"]["label"] == "powiat zgorzelecki"
    assert field["previousEvidence"] == "Original geography evidence"
    assert field["currentEvidence"] == "Observed county paragraph"
    assert field["status"] == "FIELD_CHANGED"
    associated = field["businessObject"]["paths"]
    assert {tuple(i["name"] for i in p["steps"]) for p in associated} >= {
        ("Nabór R16", "Dotacje na usługi rozwojowe"),
        ("Nabór R16", "Second programme"),
        ("powiat zgorzelecki",),
    }
    assert (
        await client.get(f"/monitoring/sources/{unrelated.id}/review", headers=OPERATOR)
    ).json()["associatedObjects"] == []
    for query in ("BUR-R16", "Obszar", "Second programme"):
        page = (
            await client.get(
                "/monitoring/attention/sources",
                headers=OPERATOR,
                params={"includeAll": "true", "search": query, "limit": 1},
            )
        ).json()
        assert page["total"] == 1 and page["items"][0]["id"] == src.id
    checks = (
        await client.get(
            "/monitoring/checks", headers=OPERATOR, params={"issue": "changed", "search": "Nabór"}
        )
    ).json()
    assert checks["items"][0]["id"] == now["jobId"]
    assert (await client.get("/monitoring/checks")).status_code == 401
    assert (
        await client.get("/monitoring/checks", headers=OPERATOR, params={"offset": 500})
    ).json()["items"] == []
    task = field["task"]["id"]
    details = (await client.get(f"/tasks/{task}?display=true")).json()
    assert details["display"]["objects"][0]["id"] == operator.id
    assert details["display"]["fields"][0]["name"] == "Obszar"
    assert details["display"]["source"]["url"] == src.url
    origin = (await client.get(f"/monitoring/reviews/{task}", headers=OPERATOR)).json()
    assert origin["checkId"] == field["task"]["originCheckId"] == previous["jobId"]
    assert origin["snapshot"]["id"] == previous["sourceSnapshotId"]
    snapshots = {snap["id"]: snap for snap in (origin["snapshot"], payload["snapshot"])}
    attached = {
        r["reference_id"]: details["display"]["referenceDisplays"][str(r["id"])]
        for r in details["references"]
        if r["reference_type"] == "source_snapshot"
    }
    assert origin["snapshot"]["id"] in attached
    for snapshot_id, recorded in attached.items():
        assert recorded["sourceId"] == snapshots[snapshot_id]["source_id"]
        assert recorded["capturedAt"] == snapshots[snapshot_id]["fetched_at"]
    grouped = (
        await client.get(
            "/monitoring/objects", headers=OPERATOR, params={"search": "BUR-R16", "limit": 1}
        )
    ).json()
    assert grouped["total"] == 1 and grouped["items"][0]["object"]["id"] == operator.id
    inbox = (
        await client.get(
            "/tasks/inbox", params={"display": True, "search": "BUR-R16", "order": "source"}
        )
    ).json()
    assert task in {item["task"]["id"] for item in inbox["items"]}
    wf = (await client.get("/tasks/workflows", params={"search": "Obszar", "limit": 1})).json()
    assert wf["items"][0]["display"]["snapshotAt"]
    wid = wf["items"][0]["id"]
    latest = (
        await client.get("/monitoring/workflow-checks", headers=OPERATOR, params={"ids": wid})
    ).json()
    assert latest[str(wid)]["snapshotId"] == wf["items"][0]["source_snapshot_id"]
    assert (await client.get("/monitoring/workflow-checks", params={"ids": wid})).status_code == 401
    if studio := os.getenv("BURBOT_SELECTOR_STUDIO_DIR"):
        app = monitoring_app(domain)
        app.include_router(business_router, prefix="/api/v1")
        async with domain.factory.begin() as s:
            s.add(
                MonitoringJob(
                    source_id=unrelated.id,
                    reason="manual",
                    status="failed",
                    url=unrelated.url,
                    origins=["https://arleg.eu"],
                    error_code="UNKNOWN_FAILURE",
                )
            )
        await verify_live_studio(
            app,
            Path(studio),
            {
                "source": src.id,
                "task": task,
                "operator": operator.id,
                "check": now["jobId"],
                "snapshot": now["sourceSnapshotId"],
            },
            spec="business-context.spec.mjs",
            variable="BURBOT_STUDIO_CONTEXT_CASE",
        )
    async with domain.factory() as s:
        await TasksService(s).change_task_status(task, TaskStatusChangeRequest(status="completed"))
    done = (await client.get("/tasks/completed?display=true")).json()
    assert task in {item["task"]["id"] for item in done["items"]}
    assert (await domain.call(lambda s: s.data.get_object(operator.id))).fields == operator.fields
    async with domain.factory() as s:
        stamps = []
        engine = s.bind.sync_engine

        def count(*args):
            stamps.append(1)

        event.listen(engine, "before_cursor_execute", count)
        try:
            await business_contexts(s, [operator.id])
            one = len(stamps)
            stamps.clear()
            all_objs = await business_contexts(s, [operator.id, geo.id, grant.id, another.id])
            assert len(stamps) == one
            assert len(all_objs[geo.id]["paths"]) > 1
        finally:
            event.remove(engine, "before_cursor_execute", count)

    app = monitoring_app(domain)
    app.include_router(business_router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        obj = (await api.get(f"/api/v1/business/objects/{operator.id}?display=true")).json()
        assert obj["display"]["name"] == "ARLEG S.A."
        options = (
            await api.get(
                f"/api/v1/business/fields/{area.business_entity_field_id}/options?search=zgorzelecki"
            )
        ).json()
        assert options["items"] == [{"id": geo.id, "name": "powiat zgorzelecki"}]
        temporal = (
            await api.get(
                f"/api/v1/business/objects/{operator.id}",
                params={
                    "display": True,
                    "known_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
                },
            )
        ).json()
        assert temporal["display"]["paths"] == []
    # The shared recruitment is a valid bridge between different projects, not an ownership link.
    async with domain.factory() as session:
        paths = (await business_contexts(session, [grant.id], limit=100))[grant.id]["paths"]
        assert any(p["direction"] == "mixed" and p["steps"][-1]["id"] == another.id for p in paths)
        first = (await business_contexts(session, [grant.id], limit=1))[grant.id]
        second = (await business_contexts(session, [grant.id], offset=1, limit=1))[grant.id]
        assert first["pathTotal"] == second["pathTotal"] == len(paths)
        assert first["paths"] != second["paths"]
    assert now["jobId"] != previous["jobId"]

    # A manual task can refer to a different source and an older capture.
    manual = await client.post(
        f"/tasks/workflows/{wid}/tasks",
        json={
            "source_id": src.id,
            "source_snapshot_id": now["sourceSnapshotId"],
            "type": "review_business_object",
            "reason": "manual",
            "references": [
                {"role": "context", "reference_type": "source", "reference_id": unrelated.id},
                {
                    "role": "context",
                    "reference_type": "source_snapshot",
                    "reference_id": previous["sourceSnapshotId"],
                },
                {
                    "role": "target",
                    "reference_type": "business_entity",
                    "reference_id": operator.business_entity_id,
                },
            ],
        },
    )
    assert manual.status_code == 201, manual.text
    detail = (await client.get(f"/tasks/{manual.json()['id']}?display=true")).json()
    labels = detail["display"]["referenceDisplays"]
    assert {labels[str(r["id"])].get("label") for r in detail["references"]} >= {
        unrelated.url,
        "Operator",
    }
    historical = next(
        r
        for r in detail["references"]
        if r["reference_type"] == "source_snapshot"
        and r["reference_id"] == previous["sourceSnapshotId"]
    )
    assert labels[str(historical["id"])]["capturedAt"] != detail["display"]["snapshotAt"]
    async with domain.factory() as session:
        with pytest.raises(TaskConflict, match="does not match"):
            await TasksService(session).create_workflow_task(
                wid,
                TaskCreateRequest(
                    source_id=unrelated.id,
                    source_snapshot_id=now["sourceSnapshotId"],
                    type="review_business_object",
                ),
            )


async def test_failure_diagnostics_are_scoped_and_safe(domain, client):
    async with domain.factory.begin() as s:
        source = Source(type="HTML", state="ACTIVE", url="https://arleg.eu/projekty/74a/")
        s.add(source)
        await s.flush()
        s.add(MonitoringSource(source_id=source.id, url=source.url, origins=["https://arleg.eu"]))
        await s.flush()
        job = MonitoringJob(
            source_id=source.id,
            status="failed",
            url=source.url,
            origins=["https://arleg.eu"],
            reason="manual",
            error_code="UNKNOWN_FAILURE",
        )
        s.add(job)
    item = (
        await client.get("/monitoring/checks", headers=OPERATOR, params={"issue": "failed"})
    ).json()["items"][0]
    assert item["failure"]["step"] is None and not item["failure"]["exactCauseAvailable"]
    assert item["fieldEvaluationCount"] is None
    d = check_display(
        status="failed",
        code="PAGE_TIMEOUT",
        claimed=None,
        acquired=None,
        attempts=2,
        processing=0,
        results=None,
        policy={"mode": "full"},
        archive={"status": "partial", "missing": 1},
    )
    assert d["fieldEvaluationCount"] == 0 and d["failure"]["step"] == "Navigation"
    clean = safe_diagnostics(
        {
            "pageUrl": "https://user:password@example.org/page?token=secret",
            "result": {"diagnostic": "Authorization: Bearer secret", "recipeResults": []},
        }
    )
    assert clean == {"pageUrl": "https://example.org/page", "result": {"recipeResults": []}}
