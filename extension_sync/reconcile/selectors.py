"""Compare complete portable histories and their workspace-bound extraction targets."""

import json
from itertools import batched
from uuid import UUID

from sqlalchemy import or_, select

from business_layer.schemas.models import BusinessObjectField
from extension_sync.models import ExternalObjectBinding, SyncReceipt
from extension_sync.reconcile.local import BATCH, identifier, json_key, public_key
from extension_sync.schema import manifest_field, wire_id
from extraction.schemas.selector import Selector, SelectorEvaluation
from extraction.schemas.selector_tree import SelectorTree, validate_selector_transition
from extraction.services.selectors import SelectorService
from sources.schemas.models import SourceSnapshot


async def server_trees(session, catalog):
    binding = ExternalObjectBinding
    query = (
        select(Selector)
        .join(BusinessObjectField, BusinessObjectField.id == Selector.business_object_field_id)
        .join(binding, binding.business_object_id == BusinessObjectField.business_object_id)
        .where(
            binding.workspace_id == catalog.workspace.id,
            binding.business_model_id == catalog.model.id,
        )
        .order_by(Selector.uuid)
    )
    service = SelectorService(session)
    records = {}
    versions = {}
    snapshots = {}
    result = await session.stream_scalars(query.execution_options(yield_per=BATCH))
    async for rows in result.partitions(BATCH):
        trees = await service.trees(rows)
        for row in rows:
            tree, history = trees[row.id]
            records[str(row.uuid)] = (row, tree)
            for version in history:
                versions[version.id] = (str(version.uuid), row.source_id)
                if version.created_from_snapshot_id is not None:
                    snapshots[str(version.uuid)] = version.created_from_snapshot_id
    source_ids = {}
    for batch in batched(sorted(set(snapshots.values())), BATCH, strict=False):
        source_ids.update(
            {
                r.id: r.source_id
                for r in await session.execute(
                    select(SourceSnapshot.id, SourceSnapshot.source_id).where(
                        SourceSnapshot.id.in_(batch)
                    )
                )
            }
        )
    evaluations = await evaluation_links(session, catalog, versions)
    return records, {v: source_ids.get(s) for v, s in snapshots.items()}, evaluations


async def evaluation_links(session, catalog, versions):
    """The seeder preserves UUIDs. Browser captures get new IDs linked by receipts."""
    evaluations = {}
    local_ids = []
    for key in catalog.local.evaluations:
        try:
            local_ids.append(UUID(key))
        except ValueError:
            continue
    for batch in batched(local_ids, BATCH, strict=False):
        receipt_ids = {}
        for op, value in await session.execute(
            select(SyncReceipt.operation_id, SyncReceipt.result["evaluationId"].as_string()).where(
                SyncReceipt.workspace_id == catalog.workspace.id,
                SyncReceipt.operation_id.in_(batch),
            )
        ):
            if value and value.isdecimal() and len(value) <= 19 and int(value) < 2**63:
                receipt_ids[int(value)] = op
        ev = SelectorEvaluation
        query = (
            select(ev.id, ev.uuid, ev.selector_version_id, ev.provenance, SourceSnapshot.source_id)
            .outerjoin(SourceSnapshot, SourceSnapshot.id == ev.source_snapshot_id)
            .where(or_(ev.uuid.in_(batch), ev.id.in_(receipt_ids.keys())))
            .order_by(ev.id)
        )
        for row in await session.execute(query):
            target = versions.get(row.selector_version_id)
            if not target:
                continue
            version, source_id = target
            uid = receipt_ids.get(row.id, row.uuid)
            evaluations[str(uid)] = (
                version,
                row.source_id is not None and row.source_id == source_id,
                row.provenance,
                str(row.uuid),
            )
    return evaluations


def selector_source(catalog, tree, rule, cache, issues):
    sources = catalog.sources
    header = tree.selector
    source = wire_id(header.source_uuid)
    urls = {header.page_url, rule.get("pageUrl")}
    urls.update(e.get("pageUrl") for e in rule.get("selectorEvaluations", []))
    candidates = set()
    for url in sorted(urls - {None, ""}):
        found = sources.record(
            "selector",
            str(header.uuid),
            url,
            "HTML",
            json_key("source-uuid", source) if source else None,
        )
        if found:
            candidates.add(found)
        else:
            issues.append("SOURCE_BINDING_MISSING")
    if source:
        for key in [json_key("source-uuid", source), json_key("import", source)]:
            if key in sources.by_key:
                candidates.add(sources.by_key[key])
    if cache.get("sourceId"):
        candidates.add(cache["sourceId"])
    if len(candidates) > 1:
        issues.append("SOURCE_BINDING_CONFLICT")
    if len(candidates) == 1:
        choice = next(iter(candidates))
        if sources.valid(choice) and sources.grants[choice].type == "HTML":
            sources.used.add(choice)
            return choice
    issues.append("SOURCE_BINDING_MISSING")
    return None


def target_key(tree):
    target = tree.selector.target
    nested = target.target
    if nested and nested.kind != "object":
        return target.object_id, nested.kind, nested.id
    return (target.object_id, None, None)


def compare_tree(catalog, uid, tree, stored, rule, cache, snapshots):
    row, remote = stored or (None, None)
    key = target_key(tree or remote)
    issues = []
    source = None
    status = "EXACT_MATCH" if tree and remote else "LOCAL_ONLY" if tree else "SERVER_ONLY"
    if tree:
        if not catalog.bound((key[0], None, None)):
            issues.append("PARENT_UNRESOLVED")
        if not catalog.bound(key):
            issues.append("TARGET_UNBOUND")
        else:
            item = catalog.local.objects[key]
            config = manifest_field(item.kind or item.root_type, tree.selector.target.field)
            slot = catalog.slots_for(key).get(config["persistentKey"]) if config else None
            if slot is None:
                issues.append("FIELD_UNRESOLVED")
            elif row and slot.object_field_id != row.business_object_field_id:
                issues.append("SELECTOR_TARGET_MISMATCH")
        source = selector_source(catalog, tree, rule, cache, issues)
        if not cache:
            issues.append("SELECTOR_CACHE_MISSING")
        elif not row:
            issues.append("SELECTOR_CACHE_CONFLICT")
    if row:
        if not catalog.sources.valid(row.source_id):
            issues.append("SOURCE_BINDING_MISSING")
        else:
            catalog.sources.used.add(str(row.source_id))
            if source and source != str(row.source_id):
                issues.append("SOURCE_BINDING_CONFLICT")
        if cache and (
            cache.get("sourceId") != str(row.source_id)
            or cache.get("businessObjectId") != wire_id(catalog.ids.get(key))
            or cache.get("field", {}).get("businessObjectFieldId")
            != str(row.business_object_field_id)
        ):
            issues.append("SELECTOR_CACHE_CONFLICT")
        if cache.get("revision") is not None and cache["revision"] != str(row.revision):
            issues.append("SELECTOR_REVISION_CHANGED")
    if tree and remote:
        if remote.selector.migration and tree.selector.migration is None:
            tree.selector.migration = remote.selector.migration
        if tree != remote:
            try:
                if (
                    remote.selector.migration
                    and tree.selector.migration != remote.selector.migration
                ):
                    raise ValueError
                validate_selector_transition(remote, tree)
                issues.append("SELECTOR_DIFFERENT")
            except ValueError:
                issues.append("SELECTOR_VERSION_CONFLICT")
    history = {}
    for side, graph in (("local", tree), ("server", remote)):
        if graph:
            for version in graph.versions:
                version_id = str(version.uuid)
                origin = wire_id(version.created_from_snapshot_uuid)
                entry = history.setdefault(version_id, {"uuid": version_id})
                entry[side] = {
                    "number": version.version_no,
                    "status": version.status,
                    "snapshotUuid": origin,
                }
                if origin and (
                    not row or not row.source_id or snapshots.get(version_id) != row.source_id
                ):
                    issues.append("SNAPSHOT_UNRESOLVED")
                    entry["snapshotMissing"] = True
    return {
        "selectorUuid": uid,
        "status": status,
        "issues": sorted(set(issues)),
        "identity": public_key(key),
        "sourceId": source,
        "serverSourceId": wire_id(row.source_id) if row else None,
        "cachedRevision": identifier(cache.get("revision")),
        "serverRevision": wire_id(row.revision) if row else None,
        "localActiveVersionUuid": wire_id(tree.selector.active_version_uuid) if tree else None,
        "serverActiveVersionUuid": wire_id(remote.selector.active_version_uuid) if remote else None,
        "versions": list(history.values()),
    }


async def selectors(session, catalog):
    local = catalog.local
    remote, snapshots, evaluations = await server_trees(session, catalog)
    cache = {
        r["selector_uuid"].lower(): json.loads(r["binding_json"])
        for r in local.rows("backend_selector_bindings")
    }
    rules = {uid.lower(): local.rules.get(key, {}) for uid, key in local.tree_rule_ids.items()}
    for rule in local.rules.values():
        if rule.get("selectorTree"):
            rules[str(rule["selectorTree"]["selector"]["uuid"]).lower()] = rule
    trees = {}
    versions = set()
    rows = []
    for uid, data in sorted(local.trees.items()):
        try:
            tree = SelectorTree.model_validate(data).canonical_order()
        except ValueError:
            rows.append(
                {
                    "selectorUuid": identifier(uid),
                    "status": "INVALID_SELECTOR",
                    "issues": ["INVALID_SELECTOR"],
                }
            )
            continue
        trees[str(tree.selector.uuid)] = tree
        versions.update(str(v.uuid) for v in tree.versions)
    for uid in sorted(trees.keys() | remote.keys()):
        rows.append(
            compare_tree(
                catalog,
                uid,
                trees.get(uid),
                remote.get(uid),
                rules.get(uid, {}),
                cache.get(uid, {}),
                snapshots,
            )
        )
    for uid in sorted(cache.keys() - trees.keys() - remote.keys()):
        rows.append(
            {
                "selectorUuid": identifier(uid),
                "status": "ORPHAN_CACHE_ENTRY",
                "issues": ["SELECTOR_CACHE_CONFLICT"],
            }
        )
    for uid, entry in sorted(local.evaluations.items()):
        version = entry["result"].get("selectorVersionUuid")
        stored = evaluations.get(uid.lower())
        if not version or version not in versions or entry.get("versionUuid", version) != version:
            status = "EVALUATION_VERSION_UNRESOLVED"
        elif not stored:
            status = "EVALUATION_MISSING"
        elif stored[0] != version:
            status = "EVALUATION_VERSION_CONFLICT"
        elif not stored[1]:
            status = "SNAPSHOT_UNRESOLVED"
        else:
            status = "EXACT_MATCH"
        catalog.sources.evidence.append(
            {
                "id": identifier(uid),
                "versionUuid": identifier(version),
                "status": status,
                "provenance": stored[2] if stored else None,
                "serverEvaluationUuid": stored[3] if stored else None,
            }
        )
    return rows
