"""Model SQLite claim gates separately from preparation and dispatch. Never lease work."""

import json
from collections import Counter
from datetime import datetime
from itertools import batched
from uuid import UUID

from sqlalchemy import select

from extension_sync.contracts import Commit, Identity
from extension_sync.identity import external_key
from extension_sync.models import SyncReceipt
from extension_sync.operations import digest
from extension_sync.reconcile.local import BATCH, decode_key, identifier, public_key
from extension_sync.reconcile.values import EQUAL, compare
from extension_sync.schema import local_type, manifest_field, wire_id

RUNNABLE = {"QUEUED", "RETRY_PENDING", "WAITING_DEPENDENCY"}
STATUSES = RUNNABLE | {"SYNCED", "BLOCKED", "CONFLICT", "LOCAL_ONLY", "PENDING", "SYNC_ERROR"}
# A result can contain server messages, submitted values and whole object receipts.
CODES = {
    "INVALID_SYNC_TOKEN",
    "WORKSPACE_ACCESS_DENIED",
    "WORKSPACE_TOKEN_REQUIRED",
    "BACKEND_HTTP_401",
    "BACKEND_HTTP_403",
    "BACKEND_UNAVAILABLE",
    "BACKEND_RESPONSE_INVALID",
    "COMMIT_PERMISSION_REQUIRED",
    "CREATE_PERMISSION_REQUIRED",
    "SOURCE_ACCESS_DENIED",
    "REFERENCE_UNRESOLVED",
    "REFERENCE_AMBIGUOUS",
    "SOURCE_UNRESOLVED",
    "IDENTITY_REVIEW_REQUIRED",
    "SCHEMA_REVISION_CHANGED",
    "FIELD_BINDING_CHANGED",
    "CANONICAL_VALUE_CHANGED",
    "GEOGRAPHY_SCHEMA_CHANGED",
    "OBJECT_BINDING_CHANGED",
    "FIELD_UNSUPPORTED",
    "OPERATION_ID_REUSED",
}


def millis(value):
    if not value:
        return 0
    try:
        dt = datetime.fromisoformat(value)
        return int(dt.timestamp() * 1000) if dt.utcoffset() is not None else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def payload(raw):
    try:
        result = json.loads(raw or "{}")
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


def identity_key(identity):
    return decode_key(external_key(Identity.model_validate(identity)))


def dependency(catalog, dep):
    kind = dep["type"]
    if kind == "reference" and dep.get("lookup"):
        lookup = json.loads(dep["lookup"])
        if lookup[0] == "parent":
            kind = "parent"
    if dep["type"] == "source":
        value = dep["value"]
        cached = catalog.sources.resolve(value, coordinator=True)
        server = catalog.sources.resolve(value)
        key = None
    else:
        key = decode_key(dep["key"]) if dep.get("key") else None
        entry = catalog.local.cache.get(key, {})
        cached = (
            entry.get("business_object_id") if entry.get("identity_key") == dep.get("key") else None
        )
        server = wire_id(catalog.bound(key))
    if dep.get("ambiguous"):
        status = "AMBIGUOUS"
    elif not server:
        status = "UNRESOLVED"
    elif not cached:
        status = "CACHE_MISSING"
    elif server != cached:
        status = "CACHE_CONFLICT"
    else:
        status = "RESOLVED"
    return {
        "type": kind if kind in {"parent", "source", "reference"} else "unknown",
        "identity": public_key(key) if key else None,
        "status": status,
        "serverId": server,
        "resolvedByCoordinator": bool(cached),
    }


def head(slot, version):
    return (
        str(slot.object_field_id),
        version,
        wire_id(slot.value_id),
        slot.collection_revision or 0,
    )


def pin(data):
    return (
        (
            data.get("businessObjectFieldId"),
            data.get("fieldVersionId"),
            data.get("valueId"),
            data.get("collectionRevision") or 0,
        )
        if data
        else None
    )


def check_fields(catalog, key, intent, prepared, prior):
    issues = set()
    item = catalog.local.objects.get(key)
    if not item:
        return {"TARGET_UNBOUND"}
    fields = catalog.fields.get(item.entity_type, {})
    patches = prepared.fields if prepared else intent["fields"]
    for patch in patches:
        name = patch.persistent_key if prepared else patch.get("persistentKey")
        config = fields.get(name)
        slot = catalog.slots_for(key).get(name)
        if item.kind == "geography" and name == "value":
            issues.add("GEOGRAPHY_SCHEMA_CHANGED")
        if not config or config.get("readonly") or config["definition"].get("system"):
            issues.add("FIELD_UNSUPPORTED")
            continue
        if not slot:
            issues.add("FIELD_BINDING_CHANGED")
            continue
        if not prepared and (item.entity_type, name) in catalog.stale_fields:
            issues.add("FIELD_BINDING_CHANGED")
        if not prepared and (item.entity_type, name) not in catalog.local.registry_fields:
            issues.add("FIELD_UNSUPPORTED")
        current = head(slot, config["fieldVersionId"])
        if prepared:
            expected = (
                patch.business_object_field_id,
                patch.field_version_id,
                patch.expected_value_id,
                patch.expected_collection_revision if config["definition"]["type"] == "list" else 0,
            )
            if current[:2] != expected[:2]:
                issues.add("FIELD_BINDING_CHANGED")
            elif current != expected:
                issues.add("CANONICAL_VALUE_CHANGED")
            continue
        declared = manifest_field(item.kind or item.root_type, patch["localKey"])
        if not declared or declared["persistentKey"] != name:
            issues.add("FIELD_UNSUPPORTED")
            continue

        def ref(kind, value, local):
            return catalog.reference(item, kind, value, local)

        outcome = compare(config, patch["value"], slot.value, ref)
        if outcome["status"] in EQUAL:
            continue
        if outcome["status"] != "VALUE_DIFFERENT":
            issues.add(outcome["status"])
        previous = prior.get("confirmed", {}).get(name, {})
        expected = pin(intent.get("heads", {}).get(name))
        if previous and expected in (pin(previous["from"]), pin(previous["to"])):
            expected = pin(previous["to"])
        if expected != current and (
            expected or slot.value_id is not None or slot.collection_revision
        ):
            issues.add("CANONICAL_VALUE_CHANGED")
    return issues


def inspect_intent(catalog, row, prior, receipt):
    local = catalog.local
    registry = local.cached_registry
    intent = payload(row["payload_json"])
    issues = set()
    prepared = intent.get("request")
    continuous = row["identity_key"] is not None
    revision = intent.get("schemaRevisionId")
    key = decode_key(row["identity_key"]) if continuous else None
    match = "UNVERIFIABLE" if receipt else "ABSENT"
    if intent.get("operationId") != row["operation_id"]:
        issues.add("OPERATION_ID_MISMATCH")
    if continuous:
        if identity_key(intent["identity"]) != key:
            issues.add("OBJECT_BINDING_CHANGED")
        item = local.objects.get(key)
        if item and local_type(intent["identity"]["localType"]) != local_type(item.root_type):
            issues.add("OBJECT_BINDING_CHANGED")
        if intent.get("boundObjectId") and intent["boundObjectId"] != wire_id(catalog.bound(key)):
            issues.add("OBJECT_BINDING_CHANGED")
        if not catalog.bound(key):
            issues.add("TARGET_UNBOUND")
            if intent.get("canCreate") and not catalog.workspace.can_create:
                issues.add("CREATE_PERMISSION_REQUIRED")
            elif not intent.get("canCreate"):
                issues.add("IDENTITY_REVIEW_REQUIRED")
    dependencies = [dependency(catalog, dep) for dep in intent.get("dependencies", [])]
    targets = [key] if key else []
    field_issues = set()
    if prepared:
        request = Commit.model_validate(prepared)
        if (
            request.workspace_uuid != catalog.workspace.id
            or str(request.operation_id) != row["operation_id"]
        ):
            issues.add("REQUEST_SCOPE_MISMATCH")
        if receipt:
            match = "MATCH" if receipt == digest("commit", request) else "DIGEST_MISMATCH"
        if continuous and (revision != request.schema_revision_id or len(request.changes) != 1):
            issues.add("REQUEST_SCOPE_MISMATCH")
        revision = request.schema_revision_id
        for change in request.changes:
            target = decode_key(external_key(change.identity))
            if not continuous:
                targets.append(target)
            item = local.objects.get(target)
            if (
                continuous
                and target != key
                or wire_id(catalog.bound(target)) != change.business_object_id
                or not item
                or local_type(change.identity.local_type) != local_type(item.root_type)
            ):
                issues.add("OBJECT_BINDING_CHANGED")
            field_issues.update(check_fields(catalog, target, intent, change, prior))
    elif continuous:
        if not registry.get("permissions", {}).get("commit"):
            issues.add("CACHED_COMMIT_PERMISSION_MISSING")
        if registry.get("revisionId") != revision:
            issues.add("REGISTRY_REVISION_CHANGED")
        if any(d["status"] != "RESOLVED" for d in dependencies):
            issues.add("DEPENDENCY_UNRESOLVED")
        if catalog.bound(key):
            field_issues.update(check_fields(catalog, key, intent, None, prior))
    if not catalog.workspace.enabled:
        issues.add("WORKSPACE_DISABLED")
    if not catalog.workspace.can_commit:
        issues.add("COMMIT_PERMISSION_REQUIRED")
    if revision != catalog.revision:
        issues.add("SCHEMA_REVISION_CHANGED")
    if match in ("DIGEST_MISMATCH", "UNVERIFIABLE"):
        issues.add("RECEIPT_CONFLICT")
    # The backend recognizes an identical receipt before rechecking the field heads.
    if match != "MATCH":
        issues.update(field_issues)
    return {
        "targets": [public_key(k) for k in targets],
        "targetBound": bool(targets) and all(catalog.bound(k) for k in targets),
        "dependencies": dependencies,
        "prepared": bool(prepared),
        "schemaRevisionId": identifier(revision),
        "schemaRevisionValid": revision == catalog.revision,
        "receipt": match,
        "issues": sorted(issues),
    }


async def diagnose(session, catalog, as_of=None):
    local = catalog.local
    mode = local.link.get("continuous_mode")
    # Keep only coordinator metadata for predecessor lookups. Read payloads in batches.
    prior = {}
    active_until = 0
    observed = millis(local.link.get("last_synced_at"))
    for row in local.rows("backend_sync_operations"):
        result = payload(row["result_json"])
        code = result.get("code")
        prior[row["operation_id"]] = (
            row["sync_status"],
            code if isinstance(code, str) and code in CODES else None,
            result.get("confirmed", {}),
        )
        active_until = max(active_until, row["lease_until"])
        observed = max(observed, millis(row["updated_at"]), millis(row["created_at"]))
    now = as_of if as_of is not None else observed
    active = active_until > now
    results = []
    for batch in batched(local.rows("backend_sync_operations"), BATCH, strict=False):
        ids = []
        for row in batch:
            try:
                ids.append(UUID(row["operation_id"]))
            except ValueError:
                pass
        receipts = {
            str(op): key
            for op, key in await session.execute(
                select(SyncReceipt.operation_id, SyncReceipt.digest).where(
                    SyncReceipt.workspace_id == catalog.workspace.id,
                    SyncReceipt.operation_id.in_(ids),
                )
            )
        }
        for row in batch:
            op = row["operation_id"]
            status, code, _ = prior[op]
            predecessor = row["predecessor_id"]
            previous = prior.get(predecessor)
            continuous = row["identity_key"] is not None
            gates = []
            if not continuous:
                gates.append("LEGACY_QUEUE")
            if status not in RUNNABLE:
                gates.append("NON_RUNNABLE_STATUS")
            if mode is None:
                gates.append("CONTINUOUS_OFF")
            elif mode != 1:
                gates.append("CONTINUOUS_PAUSED")
            if not local.link.get("backend_origin"):
                gates.append("ORIGIN_MISSING")
            if predecessor and not previous:
                gates.append("PREDECESSOR_MISSING")
            elif (
                previous
                and previous[0] != "SYNCED"
                and previous[:2] != ("CONFLICT", "GEOGRAPHY_SCHEMA_CHANGED")
            ):
                gates.append("PREDECESSOR_PENDING")
            if active:
                gates.append("WORKSPACE_LEASE")
            if row["due_at"] > now:
                gates.append("NOT_DUE")
            receipt = receipts.get(op.lower())
            try:
                info = inspect_intent(
                    catalog, row, {"confirmed": previous[2]} if previous else {}, receipt
                )
            except (TypeError, KeyError, AttributeError, ValueError, IndexError):
                info = {
                    "issues": ["INVALID_INTENT"],
                    "receipt": "UNVERIFIABLE" if receipt else "ABSENT",
                    "targetBound": None,
                    "schemaRevisionValid": None,
                    "dependencies": [],
                    "prepared": bool(payload(row["payload_json"]).get("request")),
                }
            pending = status != "SYNCED"
            retry_safe = pending and info["receipt"] == "MATCH" and not info["issues"] and not gates
            results.append(
                {
                    "operationId": identifier(op),
                    "status": status if status in STATUSES else "UNKNOWN",
                    "continuous": continuous,
                    "attempts": row["attempt_count"],
                    "localRevision": row["local_revision"],
                    "predecessorId": identifier(predecessor),
                    "predecessorStatus": previous[0]
                    if previous and previous[0] in STATUSES
                    else None,
                    "lastCode": code,
                    "claimEvidence": "ACTIVE_LEASE"
                    if row["lease_until"] > now
                    else "EXPIRED_LEASE"
                    if row["lease_id"]
                    else "FINISHED_ATTEMPT"
                    if row["attempt_count"]
                    else "UNKNOWN",
                    "leaseUntil": row["lease_until"],
                    "dueAt": row["due_at"],
                    "claimGates": gates,
                    "eligibleByStoredState": not gates,
                    "retrySafe": retry_safe,
                    "manualReview": pending and not retry_safe,
                    **info,
                }
            )
    zero = [
        r for r in results if r["continuous"] and r["status"] == "QUEUED" and r["attempts"] == 0
    ]
    return results, {
        "mode": {None: "OFF", 0: "PAUSED", 1: "ENABLED"}[mode],
        "evaluatedAtMs": now,
        "clock": "EXPLICIT" if as_of is not None else "LATEST_STORED_EVENT",
        "originPresent": bool(local.link.get("backend_origin")),
        "registryPresent": bool(local.cached_registry),
        "workspaceEnabled": catalog.workspace.enabled,
        "canCommit": catalog.workspace.can_commit,
        "statuses": Counter(r["status"] for r in results),
        "pending": sum(r["status"] != "SYNCED" for r in results),
        "zeroAttemptQueued": len(zero),
        "zeroAttemptGates": Counter(g for r in zero for g in r["claimGates"]),
        "zeroAttemptEligible": sum(r["eligibleByStoredState"] for r in zero),
        "firstEligibleOperationId": next(
            (r["operationId"] for r in results if r["eligibleByStoredState"]), None
        ),
        "zeroAttemptPredecessors": Counter(
            r["predecessorStatus"] or "UNKNOWN"
            for r in zero
            if "PREDECESSOR_PENDING" in r["claimGates"]
        ),
        "zeroAttemptIssues": Counter(x for r in zero for x in r["issues"]),
        "receiptStatuses": Counter(r["receipt"] for r in results),
        "pendingIssues": Counter(
            x for r in results if r["status"] != "SYNCED" for x in r["issues"]
        ),
        "dependencyStatuses": Counter(
            d["status"] for r in results if r["status"] != "SYNCED" for d in r["dependencies"]
        ),
        "lastCodes": Counter(r["lastCode"] for r in results if r["lastCode"]),
        "runtimeCause": "UNVERIFIED",
    }
