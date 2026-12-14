"""Resolve scoped external identities before comparing any references."""

from collections import defaultdict
from decimal import Decimal
from itertools import batched

from sqlalchemy import Text, func, select

from business_layer.schemas.models import BusinessModel, BusinessObject, BusinessObjectFieldValue
from business_layer.services.data import DataService
from extension_sync.identity import IdentityService
from extension_sync.models import ExternalObjectBinding, SyncWorkspace
from extension_sync.reconcile.local import (
    BATCH,
    AuditError,
    contract_key,
    decode_key,
    identifier,
    public_key,
)
from extension_sync.reconcile.sources import Sources
from extension_sync.reconcile.values import EQUAL, MISSING, compare, compatible
from extension_sync.schema import DEFINITIONS, MANIFEST, local_type, manifest_field, wire_id
from scripts.burbot_sqlite_input import NESTED


class Catalog:
    def __init__(self, snapshot):
        self.local = snapshot
        self.sources = Sources(snapshot)
        self.bindings = defaultdict(list)
        self.ids = {}
        self.kinds = {}
        self.slots = {}
        self.status = {}
        self.unassigned = {}

    async def read(self, session):
        ws = self.workspace = await session.get(SyncWorkspace, self.local.workspace_uuid)
        if ws is None:
            raise AuditError("SQLite workspace UUID is unknown to this backend.")
        model = self.model = await session.get(BusinessModel, ws.business_model_id)
        if not model or model.key != MANIFEST["key"] or not model.current_revision_id:
            raise AuditError("The workspace has no registered Burbot model revision.")
        for model_id in (
            self.local.link.get("business_model_id"),
            self.local.cached_registry.get("businessModelId"),
        ):
            if model_id is not None and model_id != str(model.id):
                raise AuditError("Business model differs from the SQLite workspace.")
        self.revision = str(model.current_revision_id)
        if self.local.cached_registry.get("revisionId", self.revision) != self.revision:
            self.local.issues.append({"code": "REGISTRY_REVISION_CHANGED"})
        # registry() only reads metadata. model(), resolve() and describe() may take
        # row locks or perform per-object lookups and are deliberately not called.
        self.registry = await IdentityService(session, ws).registry(model)
        entities = {int(e["businessEntityId"]): kind for kind, e in self.registry.items()}
        self.fields = {
            kind: {f["persistentKey"]: f for f in e["fields"]} for kind, e in self.registry.items()
        }
        self.stale_fields = set()
        for kind, fields in self.fields.items():
            entity_id = self.registry[kind]["businessEntityId"]
            for name, config in fields.items():
                cached = self.local.cached_fields.get((entity_id, name))
                registry = self.local.registry_fields.get((kind, name))
                if (
                    cached
                    and (
                        cached["field_version_id"] != config["fieldVersionId"]
                        or cached["business_entity_field_id"] != config["businessEntityFieldId"]
                        or cached["schema_revision_id"] != self.revision
                    )
                    or registry
                    and any(
                        registry.get(k) != config[k]
                        for k in ("businessEntityFieldId", "fieldVersionId")
                    )
                ):
                    self.stale_fields.add((kind, name))
        await self.sources.read(session, ws)
        binding = ExternalObjectBinding
        query = (
            select(
                binding.external_object_id,
                binding.business_object_id,
                binding.business_entity_id,
                BusinessObject.archived_at,
            )
            .join(BusinessObject, BusinessObject.id == binding.business_object_id)
            .where(binding.workspace_id == ws.id, binding.business_model_id == model.id)
            .order_by(binding.business_object_id)
        )
        async for row in await session.stream(query.execution_options(yield_per=BATCH)):
            try:
                key = decode_key(row.external_object_id)
            except (TypeError, ValueError):
                self.local.issues.append(
                    {"code": "INVALID_SERVER_KEY", "businessObjectId": str(row.business_object_id)}
                )
                continue
            self.bindings[key].append(row)
            self.kinds[row.business_object_id] = entities.get(row.business_entity_id)
        # Objects unassigned to any workspace are inventory only, never candidate bindings.
        unassigned = (
            select(BusinessObject.business_entity_id, func.count())
            .outerjoin(binding, binding.business_object_id == BusinessObject.id)
            .where(
                BusinessObject.business_entity_id.in_(entities.keys()),
                BusinessObject.archived_at.is_(None),
                binding.workspace_id.is_(None),
            )
            .group_by(BusinessObject.business_entity_id)
        )
        self.unassigned = {
            entities[entity]: count for entity, count in await session.execute(unassigned)
        }
        keys = set(self.local.objects) | set(self.bindings)
        self.keys = sorted(keys, key=lambda k: (k[1] is not None, k[0], k[1] or "", k[2] or ""))
        for key in self.keys:
            self.status[key] = self.match(key)
        for key in self.local.cache.keys() - keys:
            self.local.issues.append({"code": "ORPHAN_CACHE_ENTRY", "identity": public_key(key)})

        at = await session.scalar(select(func.transaction_timestamp()))
        data = DataService(session)
        for batch in batched(sorted(self.ids.values()), BATCH, strict=False):
            numeric = {}
            for obj in await data.get_objects(batch, at=at, known_at=at):
                fields = self.fields[self.kinds[obj.id]]
                slots = {s.business_entity_field_id: s for s in obj.fields}
                self.slots[obj.id] = {
                    name: slots[int(field["businessEntityFieldId"])]
                    for name, field in fields.items()
                    if int(field["businessEntityFieldId"]) in slots
                }
                for name, slot in self.slots[obj.id].items():
                    if (
                        isinstance(slot.value, float)
                        and fields[name]["definition"]["type"] == "decimal"
                    ):
                        numeric[slot.value_id] = slot
            # A JSONB number can exceed the driver's binary float precision. Fetch
            # only those effective IDs as text, preserving the service's time slice.
            value = BusinessObjectFieldValue
            for ids in batched(numeric, BATCH, strict=False):
                for value_id, literal in await session.execute(
                    select(value.id, value.value_json.cast(Text)).where(value.id.in_(ids))
                ):
                    numeric[value_id].value = Decimal(literal)
        for key in self.keys:
            if key[1] and key in self.ids and self.status[key] == "EXACT_MATCH":
                self.check_owner(key)

    def match(self, key):
        item = self.local.objects.get(key)
        bindings = self.bindings.get(key, [])
        if len(bindings) > 1 or (item and self.local.ambiguous(item)):
            return "AMBIGUOUS"
        if item and item.kind and not self.bound((item.owner, None, None)):
            return "PARENT_UNRESOLVED"
        if item and (
            item.entity_type not in self.registry
            or item.kind
            and local_type(item.root_type) not in DEFINITIONS[item.kind]["parents"]
        ):
            return "SCHEMA_MISMATCH"
        if not bindings:
            return "LOCAL_ONLY"
        row = bindings[0]
        kind = self.kinds[row.business_object_id]
        if (
            not kind
            or (item and kind != item.entity_type)
            or (key[1] and key[1] != kind)
            or (not key[1] and kind in NESTED)
        ):
            return "IDENTITY_CONFLICT"
        if row.archived_at:
            return "ARCHIVED"
        if item:
            try:
                if row.external_object_id != contract_key(item):
                    return "IDENTITY_CONFLICT"
            except ValueError:
                return "IDENTITY_CONFLICT"
        self.ids[key] = row.business_object_id
        return "EXACT_MATCH" if item else "SERVER_ONLY"

    def check_owner(self, key):
        item = self.local.objects[key]
        owner = local_type(item.root_type) + "_owner"
        parent_id = self.ids[item.owner, None, None]
        owners = {
            k: s.value
            for k, s in self.slots[self.ids[key]].items()
            if k.endswith("_owner") and s.value is not None
        }
        if (
            owners
            and owners != {owner: parent_id}
            or any(
                k.endswith("_owner") and v is not None and (k != owner or v != item.owner)
                for k, v in item.values.items()
            )
        ):
            self.status[key] = "OWNER_CONFLICT"
        elif not owners:
            self.status[key] = "OWNER_MISSING"

    def bound(self, key):
        return self.ids.get(key) if self.status.get(key) == "EXACT_MATCH" else None

    def slots_for(self, key):
        return self.slots.get(self.ids.get(key), {})

    def reference(self, item, kind, value, local):
        if kind == "source":
            if local:
                resolved = self.sources.resolve(value)
                return int(resolved) if resolved else None
            return value if self.sources.valid(value) else None
        if not local:
            return (
                value
                if type(value) is int and self.kinds.get(value) == kind and value in self.slots
                else None
            )
        if not isinstance(value, str):
            return None
        if kind not in NESTED:
            key = (value, None, None)
            obj = self.bound(key)
            return obj if self.kinds.get(obj) == kind else None
        owners = {item.owner}
        if (
            kind == "service_category"
            and item.kind == "funding"
            and local_type(item.root_type) == "recruitment"
        ):
            parent = (item.owner, None, None)
            project = self.local.objects[parent].values.get("project_id")
            slot = self.slots_for(parent).get("project_id")
            if (
                isinstance(project, str)
                and slot
                and slot.value
                and slot.value == self.bound((project, None, None))
            ):
                owners.add(project)
        candidates = [
            (owner, kind, value) for owner in owners if (owner, kind, value) in self.local.objects
        ]
        return self.bound(candidates[0]) if len(candidates) == 1 else None

    def field_report(self, item, kind, key, name, value):
        config = self.fields.get(kind, {}).get(name)
        slot = self.slots_for(key).get(name)
        field = {"persistentKey": name}
        if not config:
            return {**field, "status": "SCHEMA_MISMATCH"}
        field.update(
            businessEntityFieldId=config["businessEntityFieldId"],
            fieldVersionId=config["fieldVersionId"],
        )
        cached = self.local.cached_fields.get((self.registry[kind]["businessEntityId"], name))
        if cached:
            field["cachedFieldVersionId"] = identifier(cached["field_version_id"])
        if (kind, name) in self.stale_fields:
            field["revisionMismatch"] = True
        cached_slot = self.local.cached_slots.get((key, name))
        if cached_slot:
            cached_id, version, value_id, revision = cached_slot
            field.update(
                cachedSlotId=identifier(cached_id),
                cachedSlotVersionId=identifier(version),
                cachedValueId=identifier(value_id),
                cachedCollectionRevision=revision if type(revision) is int else None,
            )
            if (
                not slot
                or cached_id != str(slot.object_field_id)
                or version != config["fieldVersionId"]
            ):
                field["revisionMismatch"] = True
            elif value_id != wire_id(slot.value_id) or (revision or 0) != (
                slot.collection_revision or 0
            ):
                field["cachedHeadChanged"] = True
        if slot:
            field.update(
                businessObjectFieldId=str(slot.object_field_id),
                valueId=wire_id(slot.value_id),
                validatedAgainstFieldVersionId=wire_id(slot.validated_against_field_version_id),
                collectionRevision=slot.collection_revision,
            )
            if (
                slot.validated_against_field_version_id is not None
                and str(slot.validated_against_field_version_id) != config["fieldVersionId"]
            ):
                field["validatedAgainstPriorVersion"] = True
        if not compatible(config, self.registry) or (key in self.ids and not slot):
            return {**field, "status": "SCHEMA_MISMATCH"}
        server = slot.value if slot and slot.value_id is not None else MISSING

        def reference(target, raw, local):
            return self.reference(item, target, raw, local)

        outcome = compare(config, value, server, reference)
        # An unbound object can still have typed, resolvable local references.
        if key not in self.ids and "localIssue" not in outcome:
            outcome["status"] = "NOT_COMPARED"
        return {**field, **outcome}

    def describe(self, key):
        item = self.local.objects.get(key)
        rows = self.bindings.get(key, [])
        backend = self.ids.get(key)
        kind = item.entity_type if item else self.kinds[rows[0].business_object_id]
        entity = self.registry.get(kind, {})
        status = self.status[key]
        cache = self.local.cache.get(key)
        cache_status = "MISSING"
        if cache:
            cache_status = (
                "MATCH"
                if backend
                and str(backend) == cache["business_object_id"]
                and entity.get("businessEntityId") == cache["business_entity_id"]
                and cache["sync_status"] == "SYNCED"
                else "CONFLICT"
                if cache["business_object_id"]
                else "UNBOUND"
            )
        issues = []
        if cache_status == "CONFLICT":
            issues.append("CACHE_CONFLICT")
        if item and any(
            revision not in (None, self.revision)
            for revision in (
                self.local.link.get("schema_revision_id"),
                self.local.cached_registry.get("revisionId"),
            )
        ):
            issues.append("SCHEMA_REVISION_CHANGED")
        cached = self.local.cached_entities.get(kind, {})
        if any(
            cached.get(k, entity.get(k)) != entity.get(k)
            for k in ("businessEntityId", "entityVersionId")
        ):
            issues.append("ENTITY_REVISION_CHANGED")
        if entity.get("unavailableLocalKeys"):
            issues.append("FIELD_UNAVAILABLE")
        fields = {}
        if item:
            for local, value in self.local.local_values(item).items():
                config = manifest_field(item.kind or item.root_type, local)
                if config:
                    name = config["persistentKey"]
                    if name in fields and value != fields[name]:
                        issues.append("ALIASED_VALUES_DIFFER")
                    fields[name] = value
                elif item.kind == "geography" and local in {"name", "terytCode", "nutsCode"}:
                    fields[local] = value
                elif not item.kind:
                    issues.append("UNMAPPED_LOCAL_FIELD")
        # Include every populated server field, missing slot, and stale field binding.
        for name, config in self.fields.get(kind, {}).items():
            slot = self.slots_for(key).get(name)
            if (
                backend
                and (slot is None or slot.value_id is not None)
                or (kind, name) in self.stale_fields
                or (key, name) in self.local.cached_slots
                or not compatible(config, self.registry)
            ):
                fields.setdefault(name, MISSING)
        results = [
            self.field_report(item, kind, key, name, fields[name]) for name in sorted(fields)
        ]
        if any(f.get("revisionMismatch") for f in results):
            issues.append("FIELD_REVISION_CHANGED")
        if any("SCHEMA_MISMATCH" in (f["status"], f.get("serverIssue")) for f in results):
            issues.append("SCHEMA_MISMATCH")
        schema_ok = bool(entity) and not (set(issues) - {"CACHE_CONFLICT"})
        if status == "SCHEMA_MISMATCH":
            schema_ok = False
        value_ok = all(f["status"] in EQUAL for f in results)
        result = {
            "identity": public_key(key),
            "localId": identifier(item.ref) if item else None,
            "objectType": DEFINITIONS.get(kind, {}).get("key", "Unknown"),
            "nested": bool(key[1]),
            "localPosition": self.local.positions.get(key),
            "businessObjectId": wire_id(backend),
            "bindingObjectIds": [str(r.business_object_id) for r in rows],
            "businessEntityId": entity.get("businessEntityId"),
            "entityVersionId": entity.get("entityVersionId"),
            "bindingStatus": status,
            "cacheStatus": cache_status,
            "schemaCompatible": schema_ok,
            "status": "SCHEMA_MISMATCH" if status == "EXACT_MATCH" and not schema_ok else status,
            "equivalent": value_ok if status == "EXACT_MATCH" and schema_ok else None,
            "issues": sorted(set(issues)),
            "fields": results,
        }
        if key[1]:
            parent = (key[0], None, None)
            result.update(
                parentBusinessObjectId=wire_id(self.ids.get(parent)),
                parentStatus=self.status.get(parent, "PARENT_UNRESOLVED"),
            )
        return result
