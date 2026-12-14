"""Read-only audits with migrated disposable PostgreSQL and temporary Firefox databases."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from copy import deepcopy
from uuid import uuid4

import pytest
from sqlalchemy import event, make_url, text
from test_collections_postgres import database as database
from test_extension_sync_postgres import (
    PAGE,
    PREFIX,
    auth,
    commit_payload,
    entity,
    field,
    identity,
    registry,
    resolve,
)
from test_extension_sync_postgres import workspace as workspace
from test_seed_burbot_sqlite import DDL, insert_tree
from test_selector_tree import tree

from extension_sync.reconcile import reconcile
from extension_sync.reconcile.local import AuditError, json_key
from extension_sync.reconcile.report import write_reports
from extension_sync.reconcile.values import MISSING, compare
from extraction.schemas.selector_tree import SelectorVersionDefinition
from extraction.services.selector_resolver import HtmlSelectorRuntime, evaluate_selector_version
from scripts.burbot_sqlite_input import open_sqlite

SYNC = """
PRAGMA user_version=18;
CREATE TABLE backend_workspace_identity(
 id INTEGER PRIMARY KEY, workspace_uuid TEXT, business_model_id TEXT, schema_revision_id TEXT,
 registry_json TEXT, continuous_mode INTEGER, backend_origin TEXT);
CREATE TABLE backend_object_bindings(
 workspace_uuid TEXT, identity_key TEXT, business_object_id TEXT,
 business_entity_id TEXT, sync_status TEXT);
CREATE TABLE backend_field_bindings(
 workspace_uuid TEXT, business_entity_id TEXT, persistent_key TEXT, business_entity_field_id TEXT,
 field_version_id TEXT, schema_revision_id TEXT);
CREATE TABLE backend_sync_operations(
 workspace_uuid TEXT, operation_id TEXT, local_revision INTEGER, sync_status TEXT,
 payload_json TEXT,
 result_json TEXT, created_at TEXT, updated_at TEXT, identity_key TEXT, predecessor_id TEXT,
 due_at INTEGER DEFAULT 0, attempt_count INTEGER DEFAULT 0, lease_id TEXT,
 lease_until INTEGER DEFAULT 0);
CREATE TABLE backend_source_bindings(workspace_uuid TEXT,local_source_key TEXT,canonical_url TEXT,
 source_type TEXT,backend_source_id TEXT);
CREATE TABLE backend_selector_bindings(workspace_uuid TEXT,selector_uuid TEXT,binding_json TEXT);
ALTER TABLE geographies RENAME COLUMN value TO name;
ALTER TABLE geographies ADD COLUMN teryt_code TEXT;
ALTER TABLE geographies ADD COLUMN nuts_code TEXT;
"""
STAMP = "2026-12-01T10:00:00Z"


def snapshot(path, schema, objects, **collections):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(DDL + SYNC)
        state = {"revision": 1, "version": 1, "objects": objects, "rules": [], **collections}
        db.execute("INSERT INTO workspace_state VALUES(1,1,?,?)", (json.dumps(state), STAMP))
        db.execute(
            "INSERT INTO backend_workspace_identity VALUES(1,?,?,?,?,1,?)",
            (
                schema["workspaceUuid"],
                schema["businessModelId"],
                schema["revisionId"],
                json.dumps(schema),
                "https://unused.invalid",
            ),
        )
        for obj in objects:
            db.execute(
                "INSERT OR IGNORE INTO workspace_objects(object_id,object_type,values_json) "
                "VALUES(?,?,?)",
                (obj["id"], obj["type"], json.dumps(obj["values"])),
            )
    return path


def root(key="PR_DOL_004", kind="project", **values):
    return {"id": key, "type": kind, "values": values}


async def create(ws, schema, target, **values):
    client, _, namespace, _, token, *_ = ws
    bound = await resolve(ws, target, action="create")
    requests = [commit_payload(namespace, schema, bound, key, v) for key, v in values.items()]
    if requests:
        request = requests[0]
        request["changes"][0]["fields"] = [r["changes"][0]["fields"][0] for r in requests]
        response = await client.post(PREFIX + "/commits", headers=auth(token), json=request)
        assert response.status_code == 200, response.text
    return bound["businessObjectId"]


def by_id(details, uid):
    return next(row for row in details["objects"] if row["localId"] == uid)


def fields(row):
    return {f["persistentKey"]: f for f in row["fields"]}


@pytest.mark.asyncio
async def test_identity_nested_and_effective_values(workspace, tmp_path):
    schema = await registry(workspace)
    pid = await create(
        workspace, schema, identity(), name="secret name", amount="1.000", status="ZAKONCZONY"
    )
    await create(workspace, schema, identity("remote"), name="remote")
    await create(workspace, schema, identity("r", "recruitment"), project_id=pid)

    async def nested(kind, uid, **values):
        target = identity(target={"kind": kind, "id": uid})
        return await create(workspace, schema, target, project_owner=pid, **values)

    a = await nested("file_source", "a")
    b = await nested("file_source", "b")
    await nested("document", "doc", source_file_source_ids=[a, b])
    await nested("funding", "fund", max_amount_pln="20.00")
    await nested("service_category", "remote-child")
    await nested("geography", "geo", value="historical")
    path = snapshot(
        tmp_path / "data.sqlite",
        schema,
        [
            root(name="secret name", amount=1, status="CLOSED"),
            root("r", "recruitment", project_id="PR_DOL_004", operator_id="unbound"),
            root("local", "operator", name="secret name"),
            root("dup"),
            root("dup"),
        ],
        fileSources=[{"id": key, "objectId": "PR_DOL_004"} for key in ["a", "b"]],
        operatorContacts=[{"id": "orphan", "objectId": "local", "kind": "EMAIL"}],
        serviceCategories=[{"id": "local-child", "objectId": "PR_DOL_004"}],
    )
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO document_requirements VALUES('wrong-key','PR_DOL_004',2,?)",
            (json.dumps({"id": "doc", "source_file_source_ids": ["b", "a"]}),),
        )
        db.execute(
            "INSERT INTO financing_rules VALUES('wrong-key','PR_DOL_004',3,?)",
            (json.dumps({"id": "fund", "max_amount_pln": 20}),),
        )
        db.execute("INSERT INTO geography_groups VALUES(1,'PR_DOL_004')")
        db.execute(
            "INSERT INTO geographies "
            "VALUES('geo','PR_DOL_004',1,'POLSKA','OBEJMUJE','Polska',NULL,1,NULL,NULL)"
        )
    summary, details = await reconcile(path, workspace[1])
    assert summary["bindings"]["cached"] == 0
    assert summary["roots"] == {"EXACT_MATCH": 2, "AMBIGUOUS": 1, "LOCAL_ONLY": 1, "SERVER_ONLY": 1}
    project = by_id(details, "PR_DOL_004")
    assert project["businessObjectId"] == pid and project["equivalent"], project
    assert fields(project)["status"]["status"] == "REPRESENTATION_ONLY"
    assert fields(project)["amount"]["status"] == "REPRESENTATION_ONLY"
    refs = fields(by_id(details, "r"))
    assert refs["project_id"]["status"] == "REPRESENTATION_ONLY", refs
    assert refs["project_id"]["localReferenceIds"] == [pid]
    assert refs["operator_id"]["status"] == "UNRESOLVED_REFERENCE"
    doc = by_id(details, "doc")
    assert doc["localPosition"] == 2 and doc["parentBusinessObjectId"] == pid
    ordered = fields(doc)["source_file_source_ids"]
    assert ordered["status"] == "VALUE_DIFFERENT" and ordered["orderOnly"]
    assert ordered["collectionRevision"] > 0
    assert by_id(details, "fund")["equivalent"]
    assert by_id(details, "geo")["status"] == "SCHEMA_MISMATCH"
    assert by_id(details, "orphan")["status"] == "PARENT_UNRESOLVED"
    assert by_id(details, "local-child")["status"] == "LOCAL_ONLY"
    assert summary["nested"]["SERVER_ONLY"] == 1
    assert "secret name" not in json.dumps(details)


def operation(
    db,
    schema,
    *,
    request=None,
    status="QUEUED",
    predecessor=None,
    attempts=0,
    dependencies=None,
    revision=None,
    code=None,
    lease=0,
):
    uid = request["operationId"] if request else str(uuid4())
    intent = {
        "operationId": uid,
        "identity": identity(),
        "dependencies": dependencies or [],
        "schemaRevisionId": revision or schema["revisionId"],
        "request": request,
        "fields": [],
        "label": "Bearer never-emit-this-token",
    }
    db.execute(
        """INSERT INTO backend_sync_operations
      (workspace_uuid,operation_id,local_revision,sync_status,payload_json,result_json,created_at,
       updated_at,identity_key,predecessor_id,attempt_count,lease_id,lease_until)
       VALUES(?,?,1,?,?,?,?,?,?,?,?,?,?)""",
        (
            schema["workspaceUuid"],
            uid,
            status,
            json.dumps(intent),
            json.dumps({"code": code, "message": "password=private"}),
            STAMP,
            STAMP,
            json_key("PR_DOL_004", None, None),
            predecessor,
            attempts,
            "lease" if lease else None,
            lease,
        ),
    )
    return uid


@pytest.mark.asyncio
async def test_claim_vs_prepare_receipt_and_scheduling(workspace, tmp_path):
    client, factory, namespace, _, token, *_ = workspace
    schema = await registry(workspace)
    obj = await resolve(workspace, action="create")
    request = commit_payload(namespace, schema, obj, "name", "confidential")
    result = await client.post(PREFIX + "/commits", headers=auth(token), json=request)
    assert result.status_code == 200
    path = snapshot(tmp_path / "workspace", schema, [root(name="confidential")])
    key = json_key("PR_DOL_004", None, None)
    with closing(sqlite3.connect(path)) as db, db:
        dependency = {"type": "reference", "key": key, "lookup": json_key("project", "PR_DOL_004")}
        before = operation(
            db,
            schema,
            status="WAITING_DEPENDENCY",
            attempts=17,
            dependencies=[dependency],
            code="REFERENCE_UNRESOLVED",
        )
        operation(db, schema, predecessor=before)
        operation(db, schema, revision="999999")
        operation(db, schema, request=request, status="RETRY_PENDING")
        operation(db, schema, status="CONFLICT", code="GEOGRAPHY_SCHEMA_CHANGED")
        operation(
            db,
            schema,
            predecessor=db.execute(
                "SELECT operation_id FROM backend_sync_operations ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0],
        )
        operation(db, {**schema, "workspaceUuid": str(uuid4())})
    summary, details = await reconcile(path, factory)
    waiting, blocked, stale, received, _, released = details["operations"]
    assert waiting["attempts"] == 17 and waiting["claimEvidence"] == "FINISHED_ATTEMPT"
    assert waiting["dependencies"][0]["status"] == "CACHE_MISSING"
    assert waiting["targetBound"] and waiting["manualReview"]
    assert blocked["claimGates"] == ["PREDECESSOR_PENDING"]
    assert not stale["schemaRevisionValid"] and not stale["retrySafe"]
    assert received["receipt"] == "MATCH" and received["retrySafe"], received
    assert released["eligibleByStoredState"]
    assert summary["queue"]["zeroAttemptQueued"] == 3
    assert summary["queue"]["zeroAttemptEligible"] == 2
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE backend_workspace_identity SET continuous_mode=0")
        db.execute(
            "UPDATE backend_sync_operations SET payload_json="
            "replace(payload_json,'confidential','changed')"
        )
        operation(db, schema, lease=9999)
    _, details = await reconcile(path, factory, as_of_ms=9000)
    assert "WORKSPACE_LEASE" in details["operations"][1]["claimGates"]
    assert details["operations"][-1]["claimEvidence"] == "ACTIVE_LEASE"
    assert details["operations"][3]["receipt"] == "DIGEST_MISMATCH"
    assert not details["operations"][3]["retrySafe"]
    assert details["operations"][2]["claimGates"] == ["CONTINUOUS_PAUSED", "WORKSPACE_LEASE"]
    assert not any(word in json.dumps(details) for word in ("confidential", "private", "Bearer"))


@pytest.mark.asyncio
async def test_selectors_sources_and_history(workspace, tmp_path):
    client, factory, namespace, _, token, _, source, snapshot_id = workspace
    schema = await registry(workspace)
    await resolve(workspace, action="create")

    def graph():
        result = tree()
        result["selector"].update(target={"objectId": "PR_DOL_004", "field": "name"}, pageUrl=PAGE)
        result["versions"][0]["createdFromSnapshotUuid"] = str(uuid4())
        return result

    same, changed, missing, remote = [graph() for _ in range(4)]
    for definition in (same, changed, remote):
        response = await client.post(
            PREFIX + "/selectors",
            headers=auth(token),
            json={
                "workspaceUuid": namespace,
                "identity": identity(),
                "sourceId": str(source),
                "tree": definition,
                "publishReviewed": True,
            },
        )
        assert response.status_code == 200, response.text
        if definition is same:
            cached = response.json()
    version = SelectorVersionDefinition.model_validate(same["versions"][0])
    result = evaluate_selector_version(
        version, HtmlSelectorRuntime('<span id="funding">Private evidence</span>', PAGE)
    ).portable()
    op = str(uuid4())
    capture = await client.post(
        PREFIX + "/captures",
        headers=auth(token),
        json={
            "workspaceUuid": namespace,
            "operationId": op,
            "identity": identity(),
            "selectorUuid": same["selector"]["uuid"],
            "sourceSnapshotId": str(snapshot_id),
            "pageUrl": PAGE,
            "result": result,
        },
    )
    assert capture.status_code == 200, capture.text
    missing["selector"].update(
        pageUrl="https://missing.example.com/secret",
        target={"objectId": "missing", "field": "name"},
    )
    changed["versions"][0]["recipes"][0]["parts"][0]["locators"][0]["selector"] = "#edited"
    path = snapshot(tmp_path / "workspace", schema, [root()])
    with closing(sqlite3.connect(path)) as db, db:
        for uid in (op, str(uuid4())):
            db.execute(
                "INSERT INTO selector_evaluations VALUES(?,?,?,?,?)",
                (uid, str(version.uuid), STAMP, PAGE, json.dumps(result)),
            )
        for i, definition in enumerate((same, changed, missing)):
            insert_tree(db, definition, legacy_rule=f"rule{i}")
        db.execute(
            "INSERT INTO backend_selector_bindings VALUES (?,?,?)",
            (namespace, same["selector"]["uuid"], json.dumps(cached)),
        )
        db.execute(
            "INSERT INTO backend_selector_bindings VALUES (?,?,?)",
            (namespace, changed["selector"]["uuid"], json.dumps({**cached, "revision": "8947"})),
        )
        db.execute(
            "INSERT INTO backend_source_bindings VALUES (?,?,?,?,?)",
            (namespace, json_key("import", "a"), PAGE, "HTML", str(source)),
        )
    summary, details = await reconcile(path, factory)
    assert summary["selectors"] == {"EXACT_MATCH": 2, "LOCAL_ONLY": 1, "SERVER_ONLY": 1}
    rows = {r["selectorUuid"]: r for r in details["selectors"]}
    assert rows[same["selector"]["uuid"]]["issues"] == ["SNAPSHOT_UNRESOLVED"]
    assert {"SELECTOR_REVISION_CHANGED", "SELECTOR_VERSION_CONFLICT"} <= set(
        rows[changed["selector"]["uuid"]]["issues"]
    )
    assert {"SOURCE_BINDING_MISSING", "PARENT_UNRESOLVED", "TARGET_UNBOUND"} <= set(
        rows[missing["selector"]["uuid"]]["issues"]
    )
    assert summary["evidence"] == {"EXACT_MATCH": 1, "EVALUATION_MISSING": 1}
    link = next(row for row in details["evidence"] if row["id"] == op)
    assert link["provenance"] == "browser_agent_reported" and link["serverEvaluationUuid"] != op
    assert "Private evidence" not in json.dumps(details)
    assert "secret" not in json.dumps(details)


@pytest.mark.asyncio
async def test_cli_and_read_only_guards(database, workspace, tmp_path):
    engine, factory, pg_schema = database
    schema = await registry(workspace)
    await create(workspace, schema, identity(), name="private")
    path = snapshot(tmp_path / "db ?#.sqlite", schema, [root(name="secret")])
    with closing(sqlite3.connect(path)) as db, db:
        operation(db, schema)
    original = path.read_bytes()
    with open_sqlite(path, immutable=True) as db:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            db.execute("DELETE FROM backend_sync_operations")
    statements = []

    def monitor(conn, cursor, sql, params, context, executemany):
        statements.append(sql.strip().upper())

    event.listen(engine.sync_engine, "before_cursor_execute", monitor)
    try:
        summary, details = await reconcile(path, factory)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", monitor)
    assert statements[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    assert statements[1] == "SHOW TRANSACTION_READ_ONLY"
    assert all(
        s.startswith("SELECT") and "FOR UPDATE" not in s and "FOR SHARE" not in s
        for s in statements[2:]
    )
    out = tmp_path / "results"
    write_reports(out, path, summary, details)
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    assert len(before) == 3
    assert all(s not in b"".join(before.values()) for s in (b"secret", b"private", b"Bearer"))
    # Keep the subprocess in the same disposable schema used by the asyncpg fixture.
    url = make_url(os.environ["COLLECTIONS_TEST_DATABASE_URL"]).set(drivername="postgresql+psycopg")
    url = url.update_query_dict({"options": f"-c search_path={pg_schema},public"})
    cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "extension_sync.reconcile",
            "--sqlite",
            str(path),
            "--output",
            str(out),
        ],
        capture_output=True,
        timeout=60,
        env={**os.environ, "DCKR_DATABASE_URL": url.render_as_string(hide_password=False)},
    )
    assert cli.returncode == 0, cli.stderr
    assert {p.name: p.read_bytes() for p in out.iterdir()} == before
    assert original == path.read_bytes()
    assert not list(tmp_path.glob("*.sqlite-*"))
    link = tmp_path / "reconciliation-summary.json"
    link.symlink_to(path)
    with pytest.raises(AuditError):
        write_reports(tmp_path, path, summary, details)
    assert original == path.read_bytes()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE backend_workspace_identity SET business_model_id='999999'")
    with pytest.raises(AuditError, match="scope|model"):
        await reconcile(path, factory)


@pytest.mark.parametrize(
    ("definition", "a", "b", "expected"),
    [
        ({"type": "decimal"}, "1.000", "1e0", "REPRESENTATION_ONLY"),
        (
            {"type": "decimal"},
            "123456789012345678901234567891",
            "123456789012345678901234567892",
            "VALUE_DIFFERENT",
        ),
        ({"type": "decimal", "precision": 5, "scale": 2}, "10.001", "10.00", "SCHEMA_MISMATCH"),
        (
            {"type": "datetime"},
            "2026-03-04T10:00:00.000+01:00",
            "2026-03-04T09:00:00Z",
            "REPRESENTATION_ONLY",
        ),
        ({"type": "datetime"}, "2026-03-04T10:00:00", "2026-03-04T09:00:00Z", "SCHEMA_MISMATCH"),
        ({"type": "date"}, "2026-11-31", "2026-11-30", "SCHEMA_MISMATCH"),
        ({"type": "string"}, None, MISSING, "SERVER_MISSING"),
        ({"type": "string"}, MISSING, None, "LOCAL_MISSING"),
        ({"type": "integer"}, True, 1, "SCHEMA_MISMATCH"),
        (
            {"type": "list", "item": {"type": "integer"}, "unique_items": True},
            [1, 1],
            [1],
            "SCHEMA_MISMATCH",
        ),
    ],
)
def test_typed_values(definition, a, b, expected):
    assert compare({"definition": definition}, a, b, None)["status"] == expected


@pytest.mark.asyncio
async def test_workspace_scope_type_ownership_ambiguity_and_revision_drift(workspace, tmp_path):
    _, factory, namespace, other, *_ = workspace
    schema = await registry(workspace)
    pid = await create(workspace, schema, identity(), name="private")
    await create(workspace, schema, identity("other-owner"))
    await create(workspace, schema, identity("wrong-type", "operator"))
    await create(workspace, schema, identity("ambiguous"))
    await create(workspace, schema, identity("duplicate-server-key"))
    await create(workspace, schema, identity("only-in-another-workspace"))
    await create(
        workspace, schema, identity(target={"kind": "operator_assignment", "id": "assignment"})
    )
    # Exercise bad legacy external keys without relaxing the server unique constraints.
    async with factory.begin() as session:
        await session.execute(
            text("""UPDATE extension_sync_object_bindings
            SET external_object_id=:duplicate
            WHERE workspace_id=:ws AND external_object_id=:old"""),
            {
                "duplicate": json.dumps(["ambiguous", None, None]),
                "ws": namespace,
                "old": json_key("duplicate-server-key", None, None),
            },
        )
        await session.execute(
            text("""UPDATE extension_sync_object_bindings SET workspace_id=:other
            WHERE workspace_id=:ws AND external_object_id=:key"""),
            {
                "other": other,
                "ws": namespace,
                "key": json_key("only-in-another-workspace", None, None),
            },
        )
    cached = deepcopy(schema)
    cached["revisionId"] = "123456"
    field(entity(cached, "project"), "name")["fieldVersionId"] = "999999"
    path = snapshot(
        tmp_path / "data",
        cached,
        [
            root(name="private"),
            root("wrong-type"),
            root("ambiguous"),
            root("only-in-another-workspace"),
        ],
        operatorAssignments=[
            {
                "id": "assignment",
                "objectId": "PR_DOL_004",
                "operatorId": "wrong-type",
                "operatorType": "GLOWNY",
            }
        ],
    )
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO backend_object_bindings VALUES (?,?,?,?,?)",
            (
                namespace,
                json_key("PR_DOL_004", None, None),
                "999999",
                entity(schema, "project")["businessEntityId"],
                "SYNCED",
            ),
        )
        for _ in range(205):
            operation(db, cached)
    summary, details = await reconcile(path, factory)
    assert summary["queue"]["zeroAttemptQueued"] == 205
    assert summary["queue"]["pendingIssues"]["SCHEMA_REVISION_CHANGED"] == 205
    assert by_id(details, "only-in-another-workspace")["bindingStatus"] == "LOCAL_ONLY"
    assert by_id(details, "wrong-type")["status"] == "IDENTITY_CONFLICT"
    assert by_id(details, "ambiguous")["status"] == "AMBIGUOUS"
    assert by_id(details, "assignment")["status"] == "OWNER_MISSING"
    project = by_id(details, "PR_DOL_004")
    assert project["businessObjectId"] == pid and project["status"] == "SCHEMA_MISMATCH"
    assert {"CACHE_CONFLICT", "SCHEMA_REVISION_CHANGED", "FIELD_REVISION_CHANGED"} <= set(
        project["issues"]
    )
    assert fields(project)["name"]["revisionMismatch"]


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.getenv("BURBOT_RECONCILE_EXTENSION"),
    reason="Set BURBOT_RECONCILE_EXTENSION for the Node fixture",
)
async def test_real_extension_outbox_in_batches(workspace, tmp_path):
    """Use the Firefox registry writer, SQLite schema and enqueue implementation."""
    from business_layer.services.data import DataService
    from extension_sync.models import ExternalObjectBinding

    schema = await registry(workspace)
    count = 251
    result = subprocess.run(
        ["node", "tests/fixtures/reconciliation.mjs"],
        cwd=os.environ["BURBOT_RECONCILE_EXTENSION"],
        check=True,
        input=json.dumps({"registry": schema, "count": count}).encode(),
        capture_output=True,
        timeout=60,
    )
    path = tmp_path / "real.sqlite"
    path.write_bytes(result.stdout)
    factory = workspace[1]
    entity_id = int(entity(schema, "operator")["businessEntityId"])
    async with factory.begin() as session:
        service = DataService(session)
        for i in range(count):
            obj = await service.create_object(entity_id, apply_defaults=False)
            session.add(
                ExternalObjectBinding(
                    workspace_id=schema["workspaceUuid"],
                    business_model_id=int(schema["businessModelId"]),
                    business_entity_id=entity_id,
                    business_object_id=obj.object_id,
                    external_object_id=json_key(f"operator-{i}", None, None),
                )
            )
    summary, details = await reconcile(path, factory)
    assert summary["roots"] == {"EXACT_MATCH": count}
    assert summary["nested"] == {"LOCAL_ONLY": 10 * count}
    assert summary["queue"]["zeroAttemptGates"] == {"CONTINUOUS_PAUSED": 11 * count}
    # Each contact carries an operator_owner field lookup AND a parent precondition.
    assert summary["queue"]["dependencyStatuses"] == {"CACHE_MISSING": 20 * count}
    assert summary["queue"]["pendingIssues"]["DEPENDENCY_UNRESOLVED"] == 10 * count
    contact = next(op for op in details["operations"] if op["dependencies"])
    assert {dep["type"] for dep in contact["dependencies"]} == {"reference", "parent"}
    assert not details["inputIssues"]
    assert "private-" not in json.dumps(details)
    assert path.read_bytes() == result.stdout


@pytest.mark.asyncio
async def test_clean_audit_can_compare_numeric_json_without_cached_bindings(workspace, tmp_path):
    schema = await registry(workspace)
    await create(workspace, schema, identity(), amount=12.5, name="fixture")
    path = snapshot(tmp_path / "data", schema, [root(amount="12.50", name="fixture")])
    summary, details = await reconcile(path, workspace[1])
    assert summary["readiness"] == "NO_DETECTED_BLOCKERS", summary
    obj = by_id(details, "PR_DOL_004")
    assert obj["cacheStatus"] == "MISSING" and obj["equivalent"]
    assert fields(obj)["amount"]["status"] == "REPRESENTATION_ONLY"
    path.with_name("data-wal").write_bytes(b"unfinished snapshot")
    with pytest.raises(AuditError, match="standalone"):
        await reconcile(path, workspace[1])
