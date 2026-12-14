"""Atomic backend-first writes; no dependency on SQLite state or legacy outbox.

Identity creation, all field writes, and the idempotency receipt occur in the
single session transaction owned by the API route. Exceptions roll it all back.
"""
from sqlalchemy import select
from pydantic import ValidationError

from extension_sync.contracts import Identity, Id
from extension_sync.identity import external_key, local_type, reject
from extension_sync.models import ExternalObjectBinding
from extension_sync.operations import SyncOperations, parse_id


class BackendFirstOperations(SyncOperations):
    async def resolved_value(self, value, definition, binding_map):
        if value is None:
            return None
        kind = definition["type"]
        if kind == "list":
            if not isinstance(value, list):
                reject(422, "EXPECTED_COLLECTION")
            return [
                await self.resolved_value(item, definition["item"], binding_map)
                for item in value
            ]
        if kind == "reference" and isinstance(value, dict):
            try:
                identity = Identity.model_validate(value)
            except ValidationError:
                reject(422, "INVALID_REFERENCE_IDENTITY")
            bound = binding_map.get(external_key(identity))
            if bound is None:
                bound, _ = await self.binding(await self.model(), identity)
            if bound is None:
                reject(409, "REFERENCE_IDENTITY_UNRESOLVED")
            return await self.business_value(str(bound.business_object_id), definition)
        return await self.business_value(value, definition)

    async def commit_v2(self, request):
        if not self.workspace.can_commit:
            reject(403, "COMMIT_PERMISSION_REQUIRED")
        key, replay = await self.receipt("backend-first-v2-commit", request)
        if replay is not None:
            return replay.result

        model = await self.model(write=True)
        if request.schema_revision_id != str(model.current_revision_id):
            reject(409, "SCHEMA_REVISION_CHANGED", revisionId=str(model.current_revision_id))

        # Reject duplicate identities before performing any mutation.
        unique = [external_key(change.identity) for change in request.changes]
        if len(set(unique)) != len(unique):
            reject(422, "DUPLICATE_OBJECT_CHANGE")

        bindings = {}
        entities = {}
        created = []

        # Allocate all root objects first, then nested objects. The entire
        # operation remains transactional, including new identity bindings.
        for change in sorted(request.changes, key=lambda x: x.identity.target is not None):
            identity = change.identity
            id_key = external_key(identity)
            binding, entity = await self.binding(model, identity)
            if binding is not None and change.create:
                reject(409, "OBJECT_ALREADY_EXISTS")
            if binding is None and not change.create:
                reject(409, "OBJECT_IDENTITY_UNRESOLVED")
            if binding is None:
                if not self.workspace.can_create:
                    reject(403, "CREATE_PERMISSION_REQUIRED")
                if identity.target is not None:
                    await self.parent(model, identity)
                new = await self.data.create_object(
                    int(entity["businessEntityId"]), apply_defaults=False
                )
                binding = ExternalObjectBinding(
                    workspace_id=self.workspace.id,
                    external_object_id=id_key,
                    business_model_id=model.id,
                    business_entity_id=int(entity["businessEntityId"]),
                    business_object_id=new.object_id,
                )
                self.session.add(binding)
                await self.session.flush()
                created.append(id_key)
            await self.data.sync_object_fields(binding.business_object_id)
            bindings[id_key] = binding
            entities[id_key] = entity

        responses = []
        # All new identities are now bound, allowing cross-references to any
        # root or nested item submitted in the same commit.
        for change in request.changes:
            identity = change.identity
            key_id = external_key(identity)
            binding = bindings[key_id]
            entity = entities[key_id]
            current = await self.describe(model, identity, binding, entity)
            definitions = {f["persistentKey"]: f for f in entity["fields"]}
            patches = list(change.fields)
            values, expected, revisions = {}, {}, {}
            used = set()

            for patch in patches:
                field = definitions.get(patch.persistent_key)
                slot = current["objectFields"].get(patch.persistent_key)
                if field is None or slot is None:
                    reject(409, "FIELD_UNAVAILABLE")
                if patch.persistent_key in used:
                    reject(422, "DUPLICATE_FIELD_CHANGE")
                used.add(patch.persistent_key)
                if field.get("readonly") or field["definition"].get("system"):
                    reject(422, "FIELD_READ_ONLY")
                if (
                    slot["fieldVersionId"] != patch.field_version_id
                    or field["fieldVersionId"] != patch.field_version_id
                ):
                    reject(409, "FIELD_VERSION_CHANGED", object=current)

                current_revision = slot["collectionRevision"] or 0
                expected_revision = patch.expected_collection_revision
                if (
                    slot["valueId"] != patch.expected_value_id
                    or (
                        field["definition"]["type"] == "list"
                        and current_revision != expected_revision
                    )
                ):
                    reject(409, "CANONICAL_VALUE_CHANGED", object=current)

                value = await self.resolved_value(patch.value, field["definition"], bindings)
                if identity.target and patch.persistent_key.endswith("_owner"):
                    # Ownership cannot be changed by importing a value.
                    reject(422, "NESTED_OWNER_IS_SERVER_MANAGED")
                position = int(slot["businessObjectFieldId"])
                values[position] = value
                expected[position] = int(patch.expected_value_id) if patch.expected_value_id else None
                if expected_revision is not None:
                    revisions[position] = expected_revision

            if identity.target:
                owner_key = local_type(identity.local_type) + "_owner"
                owner = definitions.get(owner_key)
                if owner is None:
                    reject(409, "NESTED_OWNER_FIELD_UNAVAILABLE")
                slot = current["objectFields"].get(owner_key)
                parent = await self.parent(model, identity)
                if not slot:
                    reject(409, "NESTED_OWNER_FIELD_UNAVAILABLE")
                if slot["value"] is not None and str(slot["value"]) != str(parent.business_object_id):
                    reject(409, "NESTED_OWNER_CONFLICT")
                if slot["value"] is None:
                    position = int(slot["businessObjectFieldId"])
                    values[position] = parent.business_object_id
                    expected[position] = None

            if values:
                await self.data.assign_object_fields_values(
                    binding.business_object_id,
                    values,
                    expected_value_ids=expected,
                    expected_collection_revisions=revisions,
                )
            responses.append(await self.describe(model, identity, binding, entity))

        return self.save_receipt(
            request.operation_id,
            key,
            {
                "status": "SYNCED",
                "schemaRevisionId": request.schema_revision_id,
                "operationId": str(request.operation_id),
                "objects": responses,
                "created": [str(bindings[item].business_object_id) for item in created],
            },
        )
