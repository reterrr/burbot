"""Exercise workspace-scoped identity, approved writes and capture on PostgreSQL."""

import asyncio
import os
from copy import deepcopy
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from test_collections_postgres import database as database
from test_selector_tree import css, part, recipe, tree

from business_layer.schemas.models import BusinessModel, BusinessObject, BusinessObjectFieldValue
from business_layer.services.data import DataService
from business_layer.services.entities import EntitiesService
from extension_sync.identity import provision
from extension_sync.models import ExternalObjectBinding, SyncSourceGrant
from extension_sync.schema import DEFINITIONS, bootstrap
from extension_sync.sources import change_grant, set_policy
from extraction.schemas.models import FieldObservation
from extraction.schemas.selector import Selector, SelectorVersion
from extraction.schemas.selector_tree import SelectorVersionDefinition
from extraction.services.selector_resolver import HtmlSelectorRuntime, evaluate_selector_version
from extraction.services.selectors import SelectorService
from monitoring.models import MonitoringJob, MonitoringSource
from sources.schemas.models import Source, SourceCheckSchedule, SourceSnapshot

pytestmark = pytest.mark.asyncio
PREFIX = "/api/v1/extension-sync"
PAGE = "https://example.org/project"


@pytest_asyncio.fixture
async def workspace(database, monkeypatch):
    _, factory, _ = database
    namespace, other = uuid4(), uuid4()
    async with factory.begin() as session:
        preview = await bootstrap(session)
        assert preview["changes"] and preview["businessModelId"] is None
        assert await session.scalar(select(func.count()).select_from(BusinessModel)) == 0
        initialized = await bootstrap(session, apply=True)
        again = await bootstrap(session, apply=True)
        assert initialized["revisionId"] == again["revisionId"] and again["changes"] == []
        source = Source(type="HTML", url=PAGE, state="ACTIVE")
        session.add(source)
        await session.flush()
        snapshot = SourceSnapshot(source_id=source.id, page_url=PAGE, mime_type="text/html")
        session.add(snapshot)
        await session.flush()
        token = await provision(
            session,
            namespace,
            can_create=True,
            can_bind_existing=True,
            can_commit=True,
            source_ids=[source.id],
        )
        readonly = await provision(
            session,
            other,
            can_create=False,
            can_bind_existing=False,
            can_commit=False,
            source_ids=[],
        )

    monkeypatch.setenv("DCKR_DATABASE_URL", os.environ["COLLECTIONS_TEST_DATABASE_URL"])
    from extension_sync.api import router
    from shared.database import get_session

    app = FastAPI()
    app.include_router(router)

    async def sessions():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = sessions
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        yield client, factory, str(namespace), str(other), token, readonly, source.id, snapshot.id


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def identity(key="PR_DOL_004", kind="project", target=None):
    row = {"localObjectId": key, "localType": kind}
    if target:
        row["target"] = target
    return row


async def registry(workspace):
    client, _, _, _, token, _, _, _ = workspace
    response = await client.get(PREFIX + "/schema", headers=auth(token))
    assert response.status_code == 200, response.text
    return response.json()


async def resolve(workspace, target=None, *, status=200, **options):
    client, _, namespace, _, token, _, _, _ = workspace
    response = await client.post(
        PREFIX + "/objects/resolve",
        headers=auth(token),
        json={
            "workspaceUuid": namespace,
            "identity": target or identity(),
            **options,
        },
    )
    assert response.status_code == status, response.text
    return response.json()


def entity(schema, kind):
    return next(item for item in schema["entities"] if item["localType"] == kind)


def field(entry, key):
    return next(f for f in entry["fields"] if f["persistentKey"] == key)


async def test_bootstrap_registry_current_versions_and_verified_type_mappings(workspace):
    schema = await registry(workspace)
    assert {row["localType"] for row in schema["entities"]} == DEFINITIONS.keys()
    for row in schema["entities"]:
        assert len(row["fields"]) == len(DEFINITIONS[row["localType"]]["fields"])
    assert schema["aliases"]["nabor"]["fields"]["title"] == "external_number"
    project = entity(schema, "project")
    status = field(project, "status")
    assert status["aliases"]["CLOSED"] == "ZAKONCZONY"
    assert status["definition"]["enum_values"] == [
        "PLANOWANY",
        "AKTYWNY",
        "ZAWIESZONY",
        "ZAKONCZONY",
    ]
    assert field(entity(schema, "funding"), "max_amount_pln")["definition"]["scale"] == 2
    assert field(entity(schema, "recruitment"), "godzinaRozpoczecia")["definition"]["pattern"]
    _, factory, *_ = workspace
    async with factory.begin() as session:
        service = EntitiesService(session)
        model_id = int(schema["businessModelId"])
        desired = await service.get_schema(model_id)
        definition = next(row for row in desired.entities if row.name == "Project")
        next(
            f for f in definition.fields if f.persistent_key == "status"
        ).label = "Zmieniona etykieta"
        changes = await service.register(model_id, "label update", None, desired)
        assert changes.changed
    latest = await registry(workspace)
    updated = field(entity(latest, "project"), "status")
    assert updated["businessEntityFieldId"] == status["businessEntityFieldId"]
    assert updated["fieldVersionId"] != status["fieldVersionId"]


async def test_identity_resolve_concurrency_scope_and_exact_bigint(workspace):
    client, factory, namespace, other, token, read, _, _ = workspace
    assert (await client.get(PREFIX + "/schema")).status_code == 401
    bad = await client.post(
        PREFIX + "/objects/resolve",
        headers=auth(token),
        json={
            "workspaceUuid": other,
            "identity": identity(),
        },
    )
    assert bad.status_code == 403
    refused = await client.post(
        PREFIX + "/objects/resolve",
        headers=auth(read),
        json={
            "workspaceUuid": other,
            "identity": identity(),
            "action": "create",
        },
    )
    assert refused.status_code == 403
    assert (await resolve(workspace))["status"] == "LOCAL_ONLY"
    schema = await registry(workspace)
    stale = await resolve(
        workspace,
        action="create",
        expectedSchemaRevisionId=str(int(schema["revisionId"]) + 1),
        status=409,
    )
    assert stale["detail"]["code"] == "SCHEMA_REVISION_CHANGED"
    assert (await resolve(workspace))["status"] == "LOCAL_ONLY"
    async with factory.begin() as session:
        await session.execute(
            text("SELECT setval(pg_get_serial_sequence('business_objects','id'), 9007199254740994)")
        )
    left, right = await asyncio.gather(
        resolve(workspace, action="create", expectedSchemaRevisionId=schema["revisionId"]),
        resolve(workspace, action="create", expectedSchemaRevisionId=schema["revisionId"]),
    )
    assert left == right and left["businessObjectId"] == "9007199254740995"
    assert left["objectFields"]["status"]["valueId"] is None
    assert left["identity"]["localObjectId"] == "PR_DOL_004"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(BusinessObject)) == 1
        assert await session.scalar(select(func.count()).select_from(ExternalObjectBinding)) == 1
    legacy = identity("legacy-1", "nabor")
    assert (await resolve(workspace, legacy))["reason"] == "EXPLICIT_LEGACY_MATCH_REQUIRED"
    wrong = await resolve(
        workspace,
        legacy,
        action="bind",
        existingBusinessObjectId=left["businessObjectId"],
        status=409,
    )
    assert wrong["detail"]["code"] == "EXISTING_OBJECT_TYPE_OR_MODEL_CONFLICT"

    schema = await registry(workspace)
    async with factory.begin() as session:
        existing = await DataService(session).create_object(
            int(entity(schema, "recruitment")["businessEntityId"])
        )
    adopted = await resolve(
        workspace, legacy, action="bind", existingBusinessObjectId=str(existing.object_id)
    )
    assert adopted["businessEntityId"] == entity(schema, "recruitment")["businessEntityId"]
    assert adopted["objectFields"]["external_number"]["businessObjectFieldId"]
    duplicate = await resolve(
        workspace,
        identity("another-legacy", "nabor"),
        action="bind",
        existingBusinessObjectId=str(existing.object_id),
        status=409,
    )
    assert duplicate["detail"]["code"] == "OBJECT_ALREADY_BOUND"


def commit_payload(namespace, schema, bound, key, value):
    slot = bound["objectFields"][key]
    patch = {
        "persistentKey": key,
        "businessObjectFieldId": slot["businessObjectFieldId"],
        "fieldVersionId": slot["fieldVersionId"],
        "expectedValueId": slot["valueId"],
        "value": value,
    }
    if slot["collectionRevision"] is not None or key == "source_file_source_ids":
        patch["expectedCollectionRevision"] = slot["collectionRevision"] or 0
    return {
        "workspaceUuid": namespace,
        "operationId": str(uuid4()),
        "schemaRevisionId": schema["revisionId"],
        "changes": [
            {
                "identity": bound["identity"],
                "businessObjectId": bound["businessObjectId"],
                "fields": [patch],
            }
        ],
    }


async def test_commit_replay_history_and_conflict(workspace):
    client, factory, namespace, _, token, _, _, _ = workspace
    schema = await registry(workspace)
    bound = await resolve(workspace, action="create")
    body = commit_payload(namespace, schema, bound, "status", "AKTYWNY")

    async def send(data, expected=200):
        result = await client.post(PREFIX + "/commits", headers=auth(token), json=data)
        assert result.status_code == expected, result.text
        return result.json()

    first = await send(body)
    assert first == await send(body)
    first_slot = first["objects"][0]["objectFields"]["status"]
    assert first_slot["value"] == "AKTYWNY"
    late = commit_payload(namespace, schema, bound, "status", "PLANOWANY")
    conflict = await send(late, 409)
    assert conflict["detail"]["code"] == "CANONICAL_VALUE_CHANGED"
    assert conflict["detail"]["object"]["objectFields"]["status"]["value"] == "AKTYWNY"
    second = await send(
        commit_payload(namespace, schema, first["objects"][0], "status", "ZAKONCZONY")
    )
    assert second["objects"][0]["objectFields"]["status"]["value"] == "ZAKONCZONY"
    async with factory() as session:
        history = list(
            await session.scalars(
                select(BusinessObjectFieldValue).where(
                    BusinessObjectFieldValue.business_object_field_id
                    == int(first_slot["businessObjectFieldId"]),
                )
            )
        )
        assert {value.value_json for value in history} == {"AKTYWNY", "ZAKONCZONY"}
        assert all(
            str(value.validated_against_field_version_id) == first_slot["fieldVersionId"]
            for value in history
        )


async def test_bound_selector_and_reported_capture_use_existing_evidence(workspace):
    client, factory, namespace, _, token, _, source, snapshot = workspace
    bound = await resolve(workspace, action="create")
    original = tree(recipe(part(css("title"))))
    original["selector"]["target"] = {"objectId": "PR_DOL_004", "field": "name"}
    original["selector"]["pageUrl"] = PAGE
    payload = {
        "workspaceUuid": namespace,
        "identity": identity(),
        "sourceId": str(source),
        "tree": original,
    }
    refused = await client.post(PREFIX + "/selectors", headers=auth(token), json=payload)
    assert refused.status_code == 409
    selector = await client.post(
        PREFIX + "/selectors",
        headers=auth(token),
        json={
            **payload,
            "publishReviewed": True,
        },
    )
    assert selector.status_code == 200, selector.text
    assert (
        selector.json()["field"]["businessObjectFieldId"]
        == bound["objectFields"]["name"]["businessObjectFieldId"]
    )
    assert selector.json()["selectorUuid"] == original["selector"]["uuid"]
    version = SelectorVersionDefinition.model_validate(original["versions"][0])
    result = evaluate_selector_version(version, HtmlSelectorRuntime("<title>Example</title>", PAGE))
    report = {
        "workspaceUuid": namespace,
        "operationId": str(uuid4()),
        "identity": identity(),
        "selectorUuid": original["selector"]["uuid"],
        "sourceSnapshotId": str(snapshot),
        "pageUrl": PAGE,
        "result": result.portable(),
    }
    response = await client.post(PREFIX + "/captures", headers=auth(token), json=report)
    assert response.status_code == 200, response.text
    replay = await client.post(PREFIX + "/captures", headers=auth(token), json=deepcopy(report))
    assert replay.json() == response.json()
    observation_id = int(response.json()["observationIds"][0])
    async with factory() as session:
        obs = await session.get(FieldObservation, observation_id)
        assert obs.status == "DETECTED"
        assert (
            str(obs.business_object_field_id) == selector.json()["field"]["businessObjectFieldId"]
        )
        assert await session.scalar(select(func.count()).select_from(FieldObservation)) == 1
    assert (await resolve(workspace))["objectFields"]["name"]["valueId"] is None


async def test_nested_identity_ownership_and_ordered_file_references(workspace):
    client, _, namespace, _, token, _, _, _ = workspace
    schema = await registry(workspace)
    await resolve(workspace, action="create")
    wrong_parent = await resolve(workspace, identity("another-project"), action="create")
    doc = await resolve(
        workspace,
        identity(target={"kind": "document", "id": "doc-1"}),
        action="create",
    )
    files = [
        await resolve(
            workspace,
            identity(target={"kind": "file_source", "id": f"file-{number}"}),
            action="create",
        )
        for number in (1, 2)
    ]
    invalid = commit_payload(
        namespace, schema, doc, "project_owner", wrong_parent["businessObjectId"]
    )
    rejected = await client.post(PREFIX + "/commits", headers=auth(token), json=invalid)
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "NESTED_OWNER_CONFLICT"

    expected = [row["businessObjectId"] for row in files]
    body = commit_payload(namespace, schema, doc, "source_file_source_ids", expected)
    accepted = await client.post(PREFIX + "/commits", headers=auth(token), json=body)
    assert accepted.status_code == 200, accepted.text
    slot = accepted.json()["objects"][0]["objectFields"]["source_file_source_ids"]
    assert slot["value"] == expected
    assert slot["collectionRevision"] > 0
    stale = commit_payload(namespace, schema, doc, "source_file_source_ids", expected[::-1])
    denied = await client.post(PREFIX + "/commits", headers=auth(token), json=stale)
    assert denied.status_code == 409


async def sources_request(workspace, entries, *, apply=False, secondary=False):
    client, _, namespace, other, token, readonly, _, _ = workspace
    response = await client.post(
        PREFIX + "/sources/" + ("resolve" if apply else "preview"),
        headers=auth(readonly if secondary else token),
        json={"workspaceUuid": other if secondary else namespace, "sources": entries},
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


def source_candidate(key, url=PAGE, kind="HTML", **approval):
    return {"clientKey": key, "url": url, "type": kind, **approval}


async def configure_sources(
    workspace,
    *,
    create=False,
    grant_existing=False,
    secondary=False,
    allow_all_public_origins=False,
):
    _, factory, namespace, other, *_ = workspace
    async with factory.begin() as session:
        return await set_policy(
            session,
            UUID(other if secondary else namespace),
            [] if allow_all_public_origins else ["https://EXAMPLE.org:443/"],
            create=create,
            grant_existing=grant_existing,
            allow_all_public_origins=allow_all_public_origins,
        )


async def test_source_preview_canonicalization_and_idempotent_registration(workspace):
    _, factory, _, _, _, _, source_id, _ = workspace
    await configure_sources(workspace, create=True)
    async with factory.begin() as session:
        await session.execute(
            text("SELECT setval(pg_get_serial_sequence('sources', 'id'), 9007199254742000)")
        )
    candidates = [
        source_candidate("existing", "HTTPS://EXAMPLE.ORG:443/a/../project#details"),
        source_candidate("year-25", PAGE + "?year=2025"),
        source_candidate("same-year", PAGE + "?year=2025#details"),
        source_candidate("year-26", PAGE + "?year=2026"),
    ]
    first = await sources_request(workspace, candidates)
    assert first[0]["sourceId"] == str(source_id)
    assert first[0]["canonicalUrl"] == PAGE
    assert first[0]["status"] == "EXISTING_SOURCE"
    assert first[1]["canonicalUrl"] == first[2]["canonicalUrl"] == PAGE + "?year=2025"
    assert first[3]["canonicalUrl"] == PAGE + "?year=2026"
    assert all(row["status"] == "SOURCE_MISSING" and row["canCreate"] for row in first[1:])
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Source)) == 1
        assert await session.scalar(select(func.count()).select_from(SyncSourceGrant)) == 1
    assert (await sources_request(workspace, candidates, apply=True))[1][
        "status"
    ] == "SOURCE_MISSING"
    approved = [dict(item, allowCreate=True) for item in candidates]
    resolved = await sources_request(workspace, approved, apply=True)
    assert await sources_request(workspace, approved, apply=True) == resolved
    assert {item["status"] for item in resolved} == {"RESOLVED"}
    assert resolved[0]["sourceId"] == str(source_id)
    assert resolved[1]["sourceId"] == resolved[2]["sourceId"] == "9007199254742001"
    assert resolved[3]["sourceId"] == "9007199254742002"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Source)) == 3
        assert await session.scalar(select(func.count()).select_from(SyncSourceGrant)) == 3
        source = await session.get(Source, int(resolved[1]["sourceId"]))
        assert source.state == "UNDISCOVERED"
        assert await session.scalar(select(func.count()).select_from(SourceSnapshot)) == 1
        for model in (
            MonitoringSource,
            MonitoringJob,
            SourceCheckSchedule,
            Selector,
            BusinessObjectFieldValue,
        ):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_source_permissions_type_availability_and_bad_urls(workspace):
    _, factory, namespace, other, *_ = workspace
    candidate = source_candidate("new", PAGE + "/new", allowCreate=True, allowGrantExisting=True)
    assert (await sources_request(workspace, [candidate], apply=True))[0][
        "status"
    ] == "SOURCE_ORIGIN_DENIED"
    assert (await registry(workspace))["permissions"]["create"]
    await configure_sources(workspace, create=False, grant_existing=True)
    assert (await sources_request(workspace, [candidate], apply=True))[0][
        "status"
    ] == "SOURCE_MISSING"

    async with factory.begin() as session:
        pdf = Source(type="PDF", url=PAGE + ".pdf", state="ACTIVE")
        archived = Source(type="HTML", url=PAGE + "/archived", state="ARCHIVED")
        unrelated = Source(type="HTML", url="https://outside.example.com/", state="ACTIVE")
        session.add_all([pdf, archived, unrelated])
    rejected = await sources_request(
        workspace,
        [
            source_candidate("pdf", pdf.url),
            source_candidate("archived", archived.url),
            source_candidate("unrelated", unrelated.url),
            *[
                source_candidate(f"bad-{index}", url)
                for index, url in enumerate(
                    [
                        "ftp://example.org/file",
                        "https://name:password@example.org/",
                        "https://@example.org/",
                        "https://127.0.0.1/",
                        "https://0x7f000001/",
                        "http://intranet.local/",
                        "https://[::1]/",
                        "https://example.org/%xyz",
                        "https://example.org/?token",
                    ]
                )
            ],
        ],
    )
    assert [item["status"] for item in rejected] == [
        "SOURCE_TYPE_MISMATCH",
        "SOURCE_UNAVAILABLE",
        "SOURCE_ORIGIN_DENIED",
        *(["SOURCE_URL_INVALID"] * 9),
    ]
    assert rejected[0]["actualType"] == "PDF"
    assert "sourceId" not in rejected[2]
    entry = source_candidate("known-pdf", pdf.url, "PDF")
    pending = (await sources_request(workspace, [entry]))[0]
    assert pending["status"] == "SOURCE_GRANT_REQUIRED" and pending["canGrantExisting"]
    assert (await sources_request(workspace, [entry], apply=True))[0]["requiresGrant"]
    stale = dict(entry, allowGrantExisting=True, expectedSourceId=str(archived.id))
    assert (await sources_request(workspace, [stale], apply=True))[0]["status"] == "SOURCE_CHANGED"
    approved = dict(entry, allowGrantExisting=True, expectedSourceId=str(pdf.id))
    assert (await sources_request(workspace, [approved], apply=True))[0]["status"] == "RESOLVED"
    await configure_sources(workspace, create=True, secondary=True)
    denied = (await sources_request(workspace, [approved], apply=True, secondary=True))[0]
    assert denied["status"] == "SOURCE_GRANT_REQUIRED" and not denied["canGrantExisting"]
    async with factory.begin() as session:
        await change_grant(session, UUID(other), pdf.id, revoke=False)
    assert (await sources_request(workspace, [entry], secondary=True))[0][
        "status"
    ] == "EXISTING_SOURCE"
    async with factory.begin() as session:
        await change_grant(session, UUID(other), pdf.id, revoke=True)
        await change_grant(session, UUID(namespace), pdf.id, revoke=True)
    assert (await sources_request(workspace, [entry], secondary=True))[0][
        "status"
    ] == "SOURCE_GRANT_REQUIRED"
    assert (await sources_request(workspace, [entry]))[0]["status"] == "SOURCE_GRANT_REQUIRED"


async def test_public_origin_policy_requires_separate_source_capabilities(workspace):
    _, factory, *_ = workspace
    async with factory.begin() as session:
        existing = Source(type="HTML", url="https://records.example.com/listings", state="ACTIVE")
        session.add(existing)
    known = source_candidate("existing", existing.url)
    https = source_candidate("https", "https://archive.example.net/listings#today")
    http = source_candidate("http", "http://catalog.example.com/listings")
    new_entries = [https, http]

    await configure_sources(workspace, create=True, allow_all_public_origins=True)
    assert (await registry(workspace))["sourcePolicy"] == {
        "origins": [],
        "create": True,
        "grant_existing": False,
        "allow_all_public_origins": True,
    }
    preview = await sources_request(workspace, [*new_entries, known])
    assert all(row["status"] == "SOURCE_MISSING" and row["canCreate"] for row in preview[:2])
    assert preview[2]["status"] == "SOURCE_GRANT_REQUIRED" and not preview[2]["canGrantExisting"]
    assert (await sources_request(workspace, [https], apply=True))[0]["status"] == "SOURCE_MISSING"
    assert (await sources_request(workspace, [https], secondary=True))[0][
        "status"
    ] == "SOURCE_ORIGIN_DENIED"

    invalid_urls = [
        "http://localhost/",
        "https://intranet.local/",
        "http://192.168.1.7/",
        "https://[fd00::1]/",
        "https://name:password@example.net/",
        "file:///tmp/document.html",
    ]
    registered = await sources_request(
        workspace,
        [
            *(dict(entry, allowCreate=True) for entry in new_entries),
            dict(known, allowGrantExisting=True),
            *(
                source_candidate(f"invalid-{i}", url, allowCreate=True)
                for i, url in enumerate(invalid_urls)
            ),
        ],
        apply=True,
    )
    assert [row["status"] for row in registered] == [
        "RESOLVED",
        "RESOLVED",
        "SOURCE_GRANT_REQUIRED",
        *(["SOURCE_URL_INVALID"] * len(invalid_urls)),
    ]
    assert registered[0]["canonicalUrl"] == "https://archive.example.net/listings"
    assert registered[1]["canonicalUrl"] == http["url"]

    await configure_sources(workspace, grant_existing=True, allow_all_public_origins=True)
    new = source_candidate("new", "https://registry.example.org/listings")
    preview = await sources_request(workspace, [new, known])
    assert preview[0]["status"] == "SOURCE_MISSING" and not preview[0]["canCreate"]
    assert preview[1]["status"] == "SOURCE_GRANT_REQUIRED" and preview[1]["canGrantExisting"]
    denied = await sources_request(workspace, [dict(new, allowCreate=True), known], apply=True)
    assert [row["status"] for row in denied] == ["SOURCE_MISSING", "SOURCE_GRANT_REQUIRED"]
    approved = dict(known, allowGrantExisting=True, expectedSourceId=str(existing.id))
    for _ in range(2):
        result = (await sources_request(workspace, [approved], apply=True))[0]
        assert result["status"] == "RESOLVED" and result["sourceId"] == str(existing.id)

    await configure_sources(workspace, create=True)
    assert "allow_all_public_origins" not in (await registry(workspace))["sourcePolicy"]
    after = await sources_request(workspace, [new, known])
    assert [row["status"] for row in after] == ["SOURCE_ORIGIN_DENIED", "EXISTING_SOURCE"]
    async with factory() as session:
        for model, count in (
            (Source, 4),
            (SyncSourceGrant, 4),
            (SourceSnapshot, 1),
            (MonitoringSource, 0),
            (MonitoringJob, 0),
            (SourceCheckSchedule, 0),
        ):
            assert await session.scalar(select(func.count()).select_from(model)) == count
        created = await session.get(Source, int(registered[0]["sourceId"]))
        assert created.state == "UNDISCOVERED"


async def test_selector_preview_uses_public_origin_policy_without_granting(workspace):
    client, factory, namespace, _, token, *_ = workspace
    await resolve(workspace, action="create")
    async with factory.begin() as session:
        public = Source(type="HTML", url="https://outside.example.net/source", state="ACTIVE")
        private = Source(type="HTML", url="https://192.168.1.7/source", state="ACTIVE")
        session.add_all([public, private])
    portable = tree(recipe(part(css("title"))))
    portable["selector"].update(
        target={"objectId": "PR_DOL_004", "field": "name"}, pageUrl=public.url
    )
    entry = {"identity": identity(), "sourceId": str(public.id), "tree": portable}

    async def preview(source_id):
        response = await client.post(
            PREFIX + "/selectors/preview",
            headers=auth(token),
            json={"workspaceUuid": namespace, "selectors": [dict(entry, sourceId=str(source_id))]},
        )
        assert response.status_code == 200, response.text
        return response.json()["items"][0]["status"]

    await configure_sources(workspace, create=True, allow_all_public_origins=True)
    assert await preview(public.id) == "SOURCE_GRANT_REQUIRED"
    await configure_sources(workspace, grant_existing=True, allow_all_public_origins=True)
    assert await preview(public.id) == "SELECTOR_REVIEW_REQUIRED"
    assert await preview(private.id) == "SOURCE_GRANT_REQUIRED"
    assert await preview(9223372036854775807) == "SOURCE_GRANT_REQUIRED"
    denied = await client.post(
        PREFIX + "/selectors",
        headers=auth(token),
        json=dict(entry, workspaceUuid=namespace, publishReviewed=True),
    )
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "SOURCE_ACCESS_DENIED"
    async with factory() as session:
        assert await session.get(SyncSourceGrant, (UUID(namespace), public.id)) is None
        assert await session.scalar(select(func.count()).select_from(Selector)) == 0


async def test_concurrent_registration_uses_unique_source_and_explicit_grant(workspace):
    _, factory, *_ = workspace
    await configure_sources(workspace, create=True, grant_existing=True)
    await configure_sources(workspace, create=True, grant_existing=True, secondary=True)
    url = PAGE + "?concurrent=1"
    entries = [source_candidate("race", url, allowCreate=True)]
    first, second = await asyncio.gather(
        sources_request(workspace, entries, apply=True),
        sources_request(workspace, entries, apply=True, secondary=True),
    )
    assert {first[0]["status"], second[0]["status"]} == {"RESOLVED", "SOURCE_GRANT_REQUIRED"}
    assert first[0]["sourceId"] == second[0]["sourceId"]
    loser = (
        await sources_request(
            workspace,
            [dict(entries[0], allowGrantExisting=True, expectedSourceId=first[0]["sourceId"])],
            apply=True,
            secondary=first[0]["status"] == "RESOLVED",
        )
    )[0]
    assert loser["status"] == "RESOLVED" and loser["sourceId"] == first[0]["sourceId"]
    async with factory() as session:
        assert (
            await session.scalar(select(func.count()).select_from(Source).where(Source.url == url))
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(SyncSourceGrant)
                .where(SyncSourceGrant.source_id == int(loser["sourceId"]))
            )
            == 2
        )


async def test_bulk_selector_preview_nested_target_review_replay_and_conflict(workspace):
    client, factory, namespace, _, token, _, original_source_id, _ = workspace
    schema = await registry(workspace)
    await configure_sources(workspace, create=True)
    source = (
        await sources_request(
            workspace,
            [source_candidate("new", PAGE + "?year=2025", allowCreate=True)],
            apply=True,
        )
    )[0]
    target = {"kind": "document", "id": "doc-1"}
    nested = identity(target=target)
    portable = tree(recipe(part(css("title"))))
    portable["selector"]["target"] = {"objectId": "PR_DOL_004", "field": "label", "target": target}
    portable["selector"]["pageUrl"] = source["canonicalUrl"] + "#section"
    portable["versions"][0].update(reviewedAt="2026-11-17T11:00:00Z", reviewedBy="Local reviewer")
    entry = {
        "identity": nested,
        "sourceId": source["sourceId"],
        "sourceUrl": source["canonicalUrl"],
        "tree": portable,
    }

    async def preview(item):
        response = await client.post(
            PREFIX + "/selectors/preview",
            headers=auth(token),
            json={"workspaceUuid": namespace, "selectors": [item]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["schemaRevisionId"] == schema["revisionId"]
        return response.json()["items"][0]

    async def send(item, expected):
        response = await client.post(PREFIX + "/selectors", headers=auth(token), json=item)
        assert response.status_code == expected, response.text
        return response.json()

    assert (await preview(entry))["status"] == "OBJECT_UNRESOLVED"
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(BusinessObject)) == 0
    parent = await resolve(workspace, action="create")
    document = await resolve(workspace, nested, action="create")
    slot = document["objectFields"]["label"]["businessObjectFieldId"]
    proposed = await preview(entry)
    assert proposed["status"] == "SELECTOR_REVIEW_REQUIRED"
    assert proposed["revision"] is None and proposed["businessObjectFieldId"] == slot
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Selector)) == 0
        values = BusinessObjectFieldValue.__table__
        canonical_query = select(values).order_by(values.c.id)
        canonical_before = (await session.execute(canonical_query)).all()
    locked = {
        **entry,
        "workspaceUuid": namespace,
        "expectedRevision": None,
        "expectedSchemaRevisionId": schema["revisionId"],
        "expectedBusinessObjectFieldId": slot,
    }
    assert (await send(locked, 409))["detail"]["code"] == "SELECTOR_REVIEW_CONFIRMATION_REQUIRED"
    approved = dict(locked, publishReviewed=True)
    wrong_slot = parent["objectFields"]["name"]["businessObjectFieldId"]
    assert (await send(dict(approved, expectedBusinessObjectFieldId=wrong_slot), 409))["detail"][
        "code"
    ] == "FIELD_BINDING_CHANGED"
    accepted = await send(approved, 200)
    assert accepted["businessObjectId"] == document["businessObjectId"]
    assert accepted["field"]["businessObjectFieldId"] == slot
    assert accepted["sourceId"] == source["sourceId"]
    assert await send(approved, 200) == accepted
    result = await preview(entry)
    assert result["status"] == "ALREADY_SYNCED" and result["binding"] == accepted
    assert (await preview(dict(entry, sourceUrl=PAGE)))["reason"] == "SOURCE_CHANGED"
    conflict = dict(entry, sourceId=str(original_source_id), sourceUrl=PAGE)
    assert (await preview(conflict))["reason"] == "SELECTOR_SERVER_TARGET_MISMATCH"
    assert (await send(dict(approved, **conflict), 409))["detail"][
        "code"
    ] == "SELECTOR_SERVER_TARGET_MISMATCH"
    assert accepted["revision"] == "0"
    updated = deepcopy(portable)
    draft = tree(recipe(part(css("h2"))), status="draft")["versions"][0]
    draft.update(versionNo=2, selectorUuid=portable["selector"]["uuid"])
    updated["versions"].append(draft)
    proposed_update = await preview(dict(entry, tree=updated))
    assert proposed_update["status"] == "READY" and proposed_update["revision"] == "0"
    assert (await send(dict(locked, tree=updated), 409))["detail"][
        "code"
    ] == "SELECTOR_REVISION_CHANGED"
    accepted_update = await send(dict(locked, tree=updated, expectedRevision="0"), 200)
    assert accepted_update["revision"] == "1"
    async with factory() as session:
        service = SelectorService(session)
        row = await service.selector(UUID(portable["selector"]["uuid"]))
        stored, _ = await service.tree(row)
        assert str(row.revision) == accepted_update["revision"]
        assert stored.portable() == type(stored).model_validate(updated).portable()
        assert await session.scalar(select(func.count()).select_from(SelectorVersion)) == 2
        assert await session.scalar(select(func.count()).select_from(SourceSnapshot)) == 1
        assert (await session.execute(canonical_query)).all() == canonical_before
        for model in (FieldObservation, MonitoringSource, MonitoringJob, SourceCheckSchedule):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_backend_first_read_api_is_workspace_scoped_and_paginated(workspace):
    client, factory, namespace, other, token, readonly, _, _ = workspace
    first = await resolve(workspace, action="create")
    second = await resolve(
        workspace, identity("FUTURE_PROJECT_2", "project"), action="create"
    )
    schema = await registry(workspace)
    committed = await client.post(
        PREFIX + "/commits",
        headers=auth(token),
        json=commit_payload(namespace, schema, first, "name", "Future project from backend"),
    )
    assert committed.status_code == 200, committed.text

    missing_token = await client.get(PREFIX + "/objects")
    assert missing_token.status_code == 401
    foreign = await client.get(PREFIX + "/objects", headers=auth(readonly))
    assert foreign.status_code == 200, foreign.text
    assert foreign.json()["items"] == []
    foreign_detail = await client.get(
        PREFIX + "/objects/" + first["businessObjectId"], headers=auth(readonly)
    )
    assert foreign_detail.status_code == 404

    # Page only explicitly workspace-bound objects, with stable BIGINT cursors.
    page1 = await client.get(
        PREFIX + "/objects", headers=auth(token), params={"entity": "project", "limit": 1}
    )
    assert page1.status_code == 200, page1.text
    content = page1.json()
    assert content["workspaceUuid"] == namespace
    assert content["schemaRevisionId"] == schema["revisionId"]
    assert len(content["items"]) == 1
    assert content["nextCursor"] is not None
    page2 = await client.get(
        PREFIX + "/objects",
        headers=auth(token),
        params={"entity": "project", "limit": 1, "cursor": content["nextCursor"]},
    )
    assert page2.status_code == 200, page2.text
    assert len(page2.json()["items"]) == 1
    assert page2.json()["nextCursor"] is None
    assert {content["items"][0]["businessObjectId"], page2.json()["items"][0]["businessObjectId"]} == {
        first["businessObjectId"], second["businessObjectId"]
    }

    single = await client.get(
        PREFIX + "/objects/" + first["businessObjectId"], headers=auth(token)
    )
    assert single.status_code == 200, single.text
    assert single.json()["objectFields"]["name"]["value"] == "Future project from backend"
    assert single.json()["objectFields"]["name"]["fieldVersionId"]
    assert single.json()["objectFields"]["name"]["valueId"]
    searched = await client.get(
        PREFIX + "/objects",
        headers=auth(token),
        params={"entity": "project", "search": "Future project from backend"},
    )
    assert searched.status_code == 200, searched.text
    assert [item["businessObjectId"] for item in searched.json()["items"]] == [
        first["businessObjectId"]
    ]
    bad_type = await client.get(
        PREFIX + "/objects", headers=auth(token), params={"entity": "unknown"}
    )
    assert bad_type.status_code == 422
    assert (await client.get(
        PREFIX + "/objects", headers=auth(token), params={"limit": 101}
    )).status_code == 422
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(ExternalObjectBinding)) == 2


async def test_backend_first_read_nested_items_and_geography_contract(workspace):
    client, _, _, _, token, _, _, _ = workspace
    schema = await registry(workspace)
    geography = entity(schema, "geography")
    for key in ("value", "name", "terytCode", "nutsCode"):
        assert field(geography, key)["persistentKey"] == key
    root = await resolve(workspace, action="create")
    document = await resolve(
        workspace,
        identity(target={"kind": "document", "id": "future-document-1"}),
        action="create",
    )
    listing = await client.get(
        PREFIX + "/objects", headers=auth(token), params={"entity": "document"}
    )
    assert listing.status_code == 200, listing.text
    assert len(listing.json()["items"]) == 1
    item = listing.json()["items"][0]
    assert item["businessObjectId"] == document["businessObjectId"]
    assert item["identity"]["localObjectId"] == root["identity"]["localObjectId"]
    assert item["identity"]["localType"] == "project"
    assert item["identity"]["target"] == {"kind": "document", "id": "future-document-1"}


async def test_v2_atomic_create_nested_owner_and_receipt_replay(workspace):
    client, factory, namespace, _, token, _, _, _ = workspace
    schema = await registry(workspace)
    project = entity(schema, "project")
    geography = entity(schema, "geography")
    operation = str(uuid4())
    name = field(project, "name")
    geo_name = field(geography, "name")
    body = {
        "workspaceUuid": namespace,
        "operationId": operation,
        "schemaRevisionId": schema["revisionId"],
        "changes": [
            {
                "identity": identity("V2_PROJECT_NEW"),
                "create": True,
                "fields": [{
                    "persistentKey": "name",
                    "fieldVersionId": name["fieldVersionId"],
                    "expectedValueId": None,
                    "value": "Backend-first project",
                }],
            },
            {
                "identity": identity(
                    "V2_PROJECT_NEW", target={"kind": "geography", "id": "geo-1"}
                ),
                "create": True,
                "fields": [{
                    "persistentKey": "name",
                    "fieldVersionId": geo_name["fieldVersionId"],
                    "expectedValueId": None,
                    "value": "Rzeszow",
                }],
            },
        ],
    }
    res = await client.post(PREFIX + "/v2/commits", headers=auth(token), json=body)
    assert res.status_code == 200, res.text
    result = res.json()
    assert result["status"] == "SYNCED"
    assert len(result["objects"]) == 2
    assert result["objects"][0]["objectFields"]["name"]["value"] == "Backend-first project"
    nested = result["objects"][1]
    owner = nested["objectFields"]["project_owner"]["value"]
    assert owner == result["objects"][0]["businessObjectId"]
    assert nested["objectFields"]["name"]["value"] == "Rzeszow"
    assert (await client.post(
        PREFIX + "/v2/commits", headers=auth(token), json=body
    )).json() == result
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(BusinessObject)) == 2
        assert await session.scalar(select(func.count()).select_from(ExternalObjectBinding)) == 2

    updated = {
        "workspaceUuid": namespace,
        "operationId": str(uuid4()),
        "schemaRevisionId": schema["revisionId"],
        "changes": [{
            "identity": identity("V2_PROJECT_NEW"),
            "create": False,
            "fields": [{
                "persistentKey": "name",
                "fieldVersionId": name["fieldVersionId"],
                "expectedValueId": result["objects"][0]["objectFields"]["name"]["valueId"],
                "value": "Updated on backend",
            }],
        }],
    }
    changed = await client.post(PREFIX + "/v2/commits", headers=auth(token), json=updated)
    assert changed.status_code == 200, changed.text
    assert changed.json()["objects"][0]["objectFields"]["name"]["value"] == "Updated on backend"
    stale = dict(updated, operationId=str(uuid4()))
    denied = await client.post(PREFIX + "/v2/commits", headers=auth(token), json=stale)
    assert denied.status_code == 409
    assert denied.json()["detail"]["code"] == "CANONICAL_VALUE_CHANGED"


async def test_v2_rejects_bad_batch_without_leaking_objects(workspace):
    client, factory, namespace, other, token, readonly, _, _ = workspace
    schema = await registry(workspace)
    project = entity(schema, "project")
    title = field(project, "name")
    body = {
        "workspaceUuid": namespace,
        "operationId": str(uuid4()),
        "schemaRevisionId": schema["revisionId"],
        "changes": [
            {
                "identity": identity("V2_MUST_ROLLBACK"),
                "create": True,
                "fields": [{
                    "persistentKey": "name",
                    "fieldVersionId": title["fieldVersionId"],
                    "expectedValueId": None,
                    "value": "Must rollback",
                }],
            },
            {
                "identity": identity("V2_MUST_ROLLBACK_2"),
                "create": True,
                "fields": [{
                    "persistentKey": "name",
                    "fieldVersionId": title["fieldVersionId"],
                    "expectedValueId": None,
                    "value": "Original",
                }, {
                    "persistentKey": "nonexistent_field",
                    "fieldVersionId": title["fieldVersionId"],
                    "expectedValueId": None,
                    "value": "unsupported",
                }],
            },
        ],
    }
    refused = await client.post(PREFIX + "/v2/commits", headers=auth(token), json=body)
    assert refused.status_code == 409, refused.text
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(BusinessObject)) == 0
        assert await session.scalar(select(func.count()).select_from(ExternalObjectBinding)) == 0
    assert (await client.post(
        PREFIX + "/v2/commits", headers=auth(readonly), json={**body, "workspaceUuid": other}
    )).status_code == 403
    assert (await client.post(
        PREFIX + "/v2/commits", headers=auth(token), json={**body, "workspaceUuid": other}
    )).status_code == 403
