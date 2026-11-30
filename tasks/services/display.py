"""Batch public business identities for the selected tasks. Evidence stays operator-scoped."""

from collections import defaultdict

from sqlalchemy import select, text

from business_layer.schemas.models import (
    BusinessEntityFieldVersion,
    BusinessEntityVersion,
    BusinessObjectField,
)
from business_layer.services.value_history import temporal_predicates
from monitoring.business_context import (
    NAME_MATCHES,
    REFERENCE_CTES,
    SEARCH_CTES,
    SEARCH_WALK,
    business_contexts,
    effective,
    source_search,
    times,
)
from monitoring.presentation import source_query
from sources.schemas.models import Source, SourceSnapshot
from tasks.schemas.models import TaskReference, Workflow


async def workflow_displays(session, workflows):
    if not workflows:
        return {}
    sources = {
        s.id: {"id": s.id, "name": name, "url": s.url}
        for s, name in await session.execute(
            source_query().where(Source.id.in_({w.source_id for w in workflows}))
        )
    }
    captures = {
        (r.id, r.source_id): r.fetched_at
        for r in await session.execute(
            select(SourceSnapshot.id, SourceSnapshot.source_id, SourceSnapshot.fetched_at).where(
                SourceSnapshot.id.in_({w.source_snapshot_id for w in workflows})
            )
        )
    }
    return {
        w.id: {
            "source": sources.get(w.source_id),
            "workflowStatus": w.status,
            "snapshotAt": captures.get((w.source_snapshot_id, w.source_id)),
        }
        for w in workflows
    }


async def public_references(session, refs, contexts, fields, slots, stamp):
    """Describe exact referenced records. Monitoring observations remain in operator reviews."""
    ids = defaultdict(set)
    for ref in refs:
        ids[ref.reference_type].add(ref.reference_id)
    labels = {}
    if source_ids := ids["source"]:
        for source, name in await session.execute(source_query().where(Source.id.in_(source_ids))):
            labels["source", source.id] = {"label": name or source.url}
    if captures := ids["source_snapshot"]:
        for row in await session.execute(
            select(SourceSnapshot.id, SourceSnapshot.source_id, SourceSnapshot.fetched_at).where(
                SourceSnapshot.id.in_(captures)
            )
        ):
            labels["source_snapshot", row.id] = {
                "capturedAt": row.fetched_at,
                "sourceId": row.source_id,
            }
    if entities := ids["business_entity"]:
        entity = BusinessEntityVersion
        for oid, name in await session.execute(
            select(entity.business_entity_id, entity.label).where(
                entity.business_entity_id.in_(entities),
                *temporal_predicates(entity, stamp["at"], stamp["known"]),
            )
        ):
            labels["business_entity", oid] = {"label": name}
    for slot in slots.values():
        obj = contexts.get(slot.business_object_id, {})
        name = " · ".join(
            filter(
                None,
                (fields.get(slot.business_entity_field_id), obj.get("name") or obj.get("code")),
            )
        )
        if name:
            labels["business_object_field", slot.id] = {"label": name}
    return {
        ref.id: labels[ref.reference_type, ref.reference_id]
        for ref in refs
        if (ref.reference_type, ref.reference_id) in labels
    }


async def enrich_tasks(session, tasks, *, detailed=False):
    if not tasks:
        return
    workflows = (
        await session.scalars(
            select(Workflow).where(Workflow.id.in_({t.workflow_id for t in tasks}))
        )
    ).all()
    displays = await workflow_displays(session, workflows)
    refs = (
        await session.scalars(
            select(TaskReference)
            .where(TaskReference.task_id.in_({t.id for t in tasks}))
            .order_by(TaskReference.id)
        )
    ).all()
    objects, fields = defaultdict(set), defaultdict(set)
    slot_ids = {r.reference_id for r in refs if r.reference_type == "business_object_field"}
    slots = (
        {
            r.id: r
            for r in await session.execute(
                select(
                    BusinessObjectField.id,
                    BusinessObjectField.business_object_id,
                    BusinessObjectField.business_entity_field_id,
                ).where(BusinessObjectField.id.in_(slot_ids))
            )
        }
        if slot_ids
        else {}
    )
    for ref in refs:
        if ref.reference_type == "business_object":
            objects[ref.task_id].add(ref.reference_id)
        elif ref.reference_type == "business_field":
            fields[ref.task_id].add(ref.reference_id)
        elif ref.reference_type == "business_object_field" and (
            slot := slots.get(ref.reference_id)
        ):
            objects[ref.task_id].add(slot.business_object_id)
            fields[ref.task_id].add(slot.business_entity_field_id)
    stamp = times()
    contexts = await business_contexts(
        session, {i for ids in objects.values() for i in ids}, **stamp
    )
    ids = {i for ids in fields.values() for i in ids}
    field = BusinessEntityFieldVersion
    labels = (
        dict(
            (
                await session.execute(
                    select(field.business_entity_field_id, field.label).where(
                        field.business_entity_field_id.in_(ids),
                        *temporal_predicates(field, stamp["at"], stamp["known"]),
                    )
                )
            ).all()
        )
        if ids
        else {}
    )
    details = (
        await public_references(session, refs, contexts, labels, slots, stamp) if detailed else {}
    )
    for t in tasks:
        t.display = {
            **displays[t.workflow_id],
            **(
                {
                    "referenceDisplays": {
                        r.id: details[r.id] for r in t.references if r.id in details
                    }
                }
                if detailed
                else {}
            ),
            "objects": [contexts[i] for i in sorted(objects[t.id]) if i in contexts],
            "fields": [{"id": i, "name": labels.get(i)} for i in sorted(fields[t.id])],
        }


def matching_task_ids(search):
    return text(f"""
        WITH RECURSIVE {REFERENCE_CTES}, {NAME_MATCHES}, {SEARCH_WALK}
        SELECT r.task_id FROM task_references r LEFT JOIN business_object_fields slot
            ON r.reference_type='business_object_field' AND slot.id=r.reference_id
        WHERE (r.reference_type='business_object' AND r.reference_id IN (SELECT node FROM walk))
           OR slot.business_object_id IN (SELECT node FROM walk)
           OR EXISTS (SELECT 1 FROM business_entity_field_versions d
                WHERE d.business_entity_field_id = CASE WHEN r.reference_type='business_field'
                    THEN r.reference_id ELSE slot.business_entity_field_id END AND {effective("d")}
                AND strpos(lower(d.label), lower(:search)) > 0)
        UNION
        SELECT t.id FROM tasks t JOIN workflows w ON w.id=t.workflow_id
        JOIN sources s ON s.id=w.source_id LEFT JOIN stored_files f ON f.id=s.file_id
        WHERE strpos(lower(s.url), lower(:search)) > 0
            OR strpos(lower(f.original_name), lower(:search)) > 0
    """).bindparams(search=search, **times())


def matching_source_ids(search):
    return text(f"""WITH RECURSIVE {SEARCH_CTES} SELECT s.id FROM sources s LEFT JOIN stored_files f
        ON f.id = s.file_id WHERE {source_search()}""").bindparams(search=search, **times())
