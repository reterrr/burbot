"""Workspace-scoped, read-only canonical object queries for backend-first clients.

Only objects with an explicit ExternalObjectBinding in the authenticated
workspace are returned. This deliberately does not adopt legacy objects.
"""
import json

from fastapi import HTTPException
from sqlalchemy import Text, cast, exists, select

from business_layer.schemas.models import BusinessObject, BusinessObjectField, BusinessObjectFieldValue
from extension_sync.contracts import Identity
from extension_sync.identity import IdentityService
from extension_sync.models import ExternalObjectBinding


def fail(status, code):
    raise HTTPException(status, detail={"code": code})


def search_pattern(value: str) -> str:
    # Treat user input literally, never as LIKE wildcards.
    return "%" + value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class WorkspaceReader:
    def __init__(self, session, workspace):
        self.session = session
        self.workspace = workspace
        self.identity = IdentityService(session, workspace)

    async def context(self):
        model = await self.identity.model()
        registry = await self.identity.registry(model)
        by_id = {int(row["businessEntityId"]): kind for kind, row in registry.items()}
        return model, registry, by_id

    async def describe(self, model, by_id, binding, roots):
        try:
            raw = json.loads(binding.external_object_id)
        except (ValueError, TypeError):
            fail(409, "INVALID_EXTERNAL_IDENTITY")
        if not isinstance(raw, list) or len(raw) != 3 or not isinstance(raw[0], str):
            fail(409, "INVALID_EXTERNAL_IDENTITY")
        root_id, target_kind, target_id = raw
        kind = by_id.get(binding.business_entity_id)
        if kind is None:
            fail(409, "ENTITY_DEFINITION_UNRESOLVED")
        if target_kind is None and target_id is None:
            local_type = kind
            payload = {"localObjectId": root_id, "localType": local_type}
        else:
            if not isinstance(target_kind, str) or not isinstance(target_id, str):
                fail(409, "INVALID_EXTERNAL_IDENTITY")
            parent = roots.get(root_id)
            if parent is None:
                fail(409, "PARENT_IDENTITY_UNRESOLVED")
            local_type = by_id.get(parent.business_entity_id)
            if local_type not in {"project", "recruitment", "operator"} or target_kind != kind:
                fail(409, "IDENTITY_TYPE_CONFLICT")
            payload = {
                "localObjectId": root_id,
                "localType": local_type,
                "target": {"kind": target_kind, "id": target_id},
            }
        return await self.identity.describe(
            model,
            Identity.model_validate(payload),
            binding,
            (await self.identity.registry(model))[kind],
        )

    async def root_bindings(self, bindings):
        keys = set()
        for binding in bindings:
            try:
                raw = json.loads(binding.external_object_id)
            except (TypeError, ValueError):
                continue
            if isinstance(raw, list) and len(raw) == 3 and isinstance(raw[0], str):
                keys.add(raw[0])
        if not keys:
            return {}
        encoded = [json.dumps([key, None, None], separators=(",", ":"), ensure_ascii=True) for key in keys]
        rows = (await self.session.scalars(
            select(ExternalObjectBinding).where(
                ExternalObjectBinding.workspace_id == self.workspace.id,
                ExternalObjectBinding.business_model_id == self.workspace.business_model_id,
                ExternalObjectBinding.external_object_id.in_(encoded),
            )
        )).all()
        return {json.loads(row.external_object_id)[0]: row for row in rows}

    async def list(self, *, entity=None, search=None, limit=50, cursor=None):
        model, registry, by_id = await self.context()
        if entity is not None and entity not in registry:
            fail(422, "UNKNOWN_ENTITY_TYPE")
        query = (
            select(ExternalObjectBinding)
            .join(BusinessObject, BusinessObject.id == ExternalObjectBinding.business_object_id)
            .where(
                ExternalObjectBinding.workspace_id == self.workspace.id,
                ExternalObjectBinding.business_model_id == self.workspace.business_model_id,
                BusinessObject.archived_at.is_(None),
            )
        )
        if entity is not None:
            query = query.where(
                ExternalObjectBinding.business_entity_id == int(registry[entity]["businessEntityId"])
            )
        else:
            query = query.where(ExternalObjectBinding.business_entity_id.in_(tuple(by_id)))
        if cursor is not None:
            query = query.where(ExternalObjectBinding.business_object_id > int(cursor))
        if search:
            pattern = search_pattern(search)
            matches_value = exists(
                select(BusinessObjectField.id)
                .join(
                    BusinessObjectFieldValue,
                    BusinessObjectField.effective_value_id == BusinessObjectFieldValue.id,
                )
                .where(
                    BusinessObjectField.business_object_id == ExternalObjectBinding.business_object_id,
                    cast(BusinessObjectFieldValue.value_json, Text).ilike(pattern, escape="\\"),
                )
            )
            query = query.where(
                ExternalObjectBinding.external_object_id.ilike(pattern, escape="\\")
                | matches_value
            )
        rows = (await self.session.scalars(
            query.order_by(ExternalObjectBinding.business_object_id).limit(limit + 1)
        )).all()
        has_next = len(rows) > limit
        selected = rows[:limit]
        roots = await self.root_bindings(selected)
        items = [await self.describe(model, by_id, row, roots) for row in selected]
        return {
            "workspaceUuid": str(self.workspace.id),
            "schemaRevisionId": str(model.current_revision_id),
            "items": items,
            "nextCursor": str(selected[-1].business_object_id) if has_next else None,
        }

    async def get(self, object_id: int):
        model, _, by_id = await self.context()
        binding = await self.session.scalar(
            select(ExternalObjectBinding)
            .join(BusinessObject, BusinessObject.id == ExternalObjectBinding.business_object_id)
            .where(
                ExternalObjectBinding.workspace_id == self.workspace.id,
                ExternalObjectBinding.business_model_id == self.workspace.business_model_id,
                ExternalObjectBinding.business_object_id == object_id,
                BusinessObject.archived_at.is_(None),
            )
        )
        if binding is None:
            fail(404, "OBJECT_NOT_FOUND")
        roots = await self.root_bindings([binding])
        return await self.describe(model, by_id, binding, roots)
