"""Display context from recorded object references and explicit source bindings.

Relationship direction describes the stored field. A reference does not imply ownership.
Both axes of business time apply to the value, its collection items and its labels.
"""

from datetime import UTC, datetime

from sqlalchemy import text

from monitoring.presentation import object_presentations


def effective(alias):
    return f"""({alias}.valid_from <= :at AND ({alias}.valid_to IS NULL OR :at < {alias}.valid_to)
        AND {alias}.transaction_from <= :known AND
        ({alias}.transaction_to IS NULL OR :known < {alias}.transaction_to))"""


def times(at=None, known=None):
    now = datetime.now(UTC)
    return {"at": at or now, "known": known or now}


# Only the explicit typed channels can yield an edge. Walk through present container
# items from the effective root so removed items and detached collections disappear.
REFERENCE_CTES = f"""
    slots AS (
        SELECT s.id, s.business_object_id AS owner, s.business_entity_field_id AS field_id,
               v.value_json, v.collection_id, def.definition_json AS definition,
               coalesce(nullif(label.label, ''), f.persistent_key) AS field_label
        FROM business_object_fields s
        JOIN business_entity_fields f ON f.id = s.business_entity_field_id
        JOIN business_object_field_values v ON v.business_object_field_id = s.id
            AND {effective("v")}
        JOIN business_entity_field_versions def ON def.id = v.validated_against_field_version_id
        JOIN business_entity_field_versions label ON label.business_entity_field_id = f.id
            AND label.status = 'ACTIVE' AND {effective("label")}
        WHERE def.definition_json ->> 'type' IN ('reference', 'source', 'list')
    ),
    containers(slot_id, collection_id, item_type) AS (
        SELECT id, collection_id, definition -> 'item' FROM slots WHERE collection_id IS NOT NULL
        UNION ALL
        SELECT c.slot_id, child.id, c.item_type -> 'item' FROM containers c
        JOIN business_collection_item_versions i ON i.collection_id = c.collection_id
            AND i.present AND {effective("i")}
        JOIN business_collections child ON child.parent_item_id = i.item_id
        WHERE c.item_type ->> 'type' = 'list'
    ),
    targets AS (
        SELECT s.id AS slot_id, s.definition AS decl, s.value_json AS target
        FROM slots s WHERE s.definition ->> 'type' IN ('source', 'reference')
        UNION ALL
        SELECT c.slot_id, c.item_type,
               to_jsonb(CASE c.item_type ->> 'type' WHEN 'reference' THEN i.reference_object_id
                         WHEN 'source' THEN i.source_id END)
        FROM containers c JOIN business_collection_item_versions i
          ON i.collection_id = c.collection_id AND i.present AND {effective("i")}
        WHERE c.item_type ->> 'type' IN ('source', 'reference')
    ),
    edges AS (
        SELECT DISTINCT s.owner, obj.id AS target,
               coalesce(nullif(r.label, ''), s.field_label) AS label
        FROM targets t JOIN slots s ON s.id = t.slot_id
        JOIN business_objects obj ON obj.id = CASE WHEN jsonb_typeof(t.target) = 'number'
            AND (t.target #>> '{{}}') ~ '^[1-9][0-9]{{0,18}}$'
            THEN CASE WHEN CAST(t.target #>> '{{}}' AS numeric) <= 9223372036854775807
                THEN CAST(t.target #>> '{{}}' AS bigint) END END
        JOIN business_entity_fields field ON field.id = s.field_id
        JOIN business_entities origin ON origin.id = field.business_entity_id
        JOIN business_entities dest ON dest.id = obj.business_entity_id
            AND dest.business_model_id = origin.business_model_id
        LEFT JOIN business_entity_relation_versions r ON r.from_field_id = s.field_id
            AND r.to_entity_id = obj.business_entity_id AND r.status = 'ACTIVE' AND {effective("r")}
        WHERE t.decl ->> 'type' = 'reference' AND s.owner <> obj.id
          AND CASE WHEN t.decl ->> 'reference_entity_id' IS NOT NULL
                THEN t.decl ->> 'reference_entity_id' = CAST(obj.business_entity_id AS text)
                ELSE r.id IS NOT NULL END
    )
"""
BINDINGS = """
    bindings AS (
        SELECT sel.source_id, slot.business_object_id AS owner,
            slot.business_entity_field_id AS field_id
        FROM selectors sel JOIN business_object_fields slot
            ON slot.id = sel.business_object_field_id
          AND slot.business_entity_field_id = sel.business_entity_field_id
        WHERE sel.active_version_id IS NOT NULL
        UNION
        SELECT st.source_id, slot.business_object_id, slot.business_entity_field_id
        FROM source_object_field_trackings b
        JOIN source_field_trackings st ON st.id = b.source_field_tracking_id
        JOIN business_object_fields slot ON slot.id = b.business_object_field_id
        WHERE slot.business_entity_field_id = st.business_entity_field_id
            AND b.tracking_enabled AND b.valid_from <= :at
            AND (b.valid_to IS NULL OR :at < b.valid_to)
        UNION
        SELECT src.id, s.owner, s.field_id FROM targets t JOIN slots s ON s.id = t.slot_id
        JOIN sources src ON to_jsonb(src.id) = t.target WHERE t.decl ->> 'type' = 'source'
    )
"""
ADJACENCY = """
    adjacent(owner, target, label, direction) AS (
        SELECT owner, target, label, 'outgoing' FROM edges
        UNION ALL SELECT target, owner, label, 'incoming' FROM edges
    )
"""
# Search only needs reachability. UNION eliminates multiple paths to the same node at each depth.
SEARCH_WALK = f"""
    {ADJACENCY}, walk(node, depth) AS (
        SELECT node, 0 FROM named_nodes
        UNION
        SELECT e.target, w.depth + 1 FROM walk w JOIN adjacent e ON e.owner=w.node WHERE w.depth < 3
    )
"""
PATHS = f"""
    {ADJACENCY}, walk(root, node, path, labels, directions) AS (
        SELECT id, id, ARRAY[id], ARRAY[]::text[], ARRAY[]::text[] FROM roots
        UNION ALL
        SELECT w.root, e.target, w.path || e.target, array_append(w.labels, e.label::text),
            array_append(w.directions, e.direction)
        FROM walk w JOIN adjacent e ON e.owner = w.node
        WHERE cardinality(w.path) <= 3 AND NOT e.target = ANY(w.path)
    )
"""


async def business_contexts(session, ids, *, at=None, known=None, offset=0, limit=12):
    ids = sorted(set(ids))
    if not ids:
        return {}
    params = {**times(at, known), "ids": ids, "offset": offset, "end": offset + limit}
    rows = (
        (
            await session.execute(
                text(f"""
        WITH RECURSIVE {REFERENCE_CTES},
        roots(id) AS (SELECT unnest(CAST(:ids AS bigint[]))), {PATHS},
        ranked AS (
            SELECT root, path, labels, directions, count(*) OVER (PARTITION BY root) AS total,
                   row_number() OVER (PARTITION BY root
                       ORDER BY cardinality(path), path, labels, directions) AS n
            FROM walk WHERE cardinality(path)>1
        )
        SELECT roots.id AS root, p.path, p.labels, p.directions, coalesce(t.total,0) AS total
        FROM roots LEFT JOIN (SELECT root, max(total) AS total FROM ranked GROUP BY root) t
            ON t.root=roots.id
        LEFT JOIN ranked p ON p.root=roots.id AND p.n>:offset AND p.n<=:end
        ORDER BY roots.id,p.n
    """),
                params,
            )
        )
        .mappings()
        .all()
    )
    objects = await object_presentations(
        session,
        set(ids) | {i for row in rows for i in row.path or ()},
        params["at"],
        params["known"],
    )
    result = {i: {**objects[i], "paths": [], "pathTotal": 0} for i in ids if i in objects}
    for row in rows:
        if row.root not in result:
            continue
        result[row.root]["pathTotal"] = row.total
        if row.path:
            directions = row.directions
            result[row.root]["paths"].append(
                {
                    "direction": directions[0] if len(set(directions)) == 1 else "mixed",
                    "steps": [
                        {**objects[i], "relationLabel": label, "direction": direction}
                        for i, label, direction in zip(
                            row.path[1:], row.labels, directions, strict=True
                        )
                    ],
                }
            )
    return result


async def source_contexts(session, ids, extra_slots=()):
    if not ids:
        return {}
    params = {**times(), "ids": list(ids)}
    rows = (
        await session.execute(
            text(f"""
        WITH RECURSIVE {REFERENCE_CTES}, {BINDINGS}
        SELECT DISTINCT source_id, owner FROM bindings WHERE source_id = ANY(CAST(:ids AS bigint[]))
        ORDER BY source_id, owner
    """),
            params,
        )
    ).all()
    pairs = sorted(set([*rows, *extra_slots]))
    contexts = await business_contexts(
        session, {obj for _, obj in pairs}, at=params["at"], known=params["known"]
    )
    result = {i: [] for i in ids}
    for source, obj in pairs:
        if obj in contexts and source in result:
            result[source].append(contexts[obj])
    return result


# Search the same recorded links before LIMIT/OFFSET. Scalar text is searchable,
# while reference IDs in JSON are never treated as names.
NAME_MATCHES = f"""
    named_nodes AS (
        SELECT DISTINCT s.business_object_id AS node FROM business_object_fields s
        JOIN business_entity_fields f ON f.id = s.business_entity_field_id
        JOIN business_entity_field_versions d ON d.business_entity_field_id = f.id
            AND d.status = 'ACTIVE' AND {effective("d")}
        LEFT JOIN business_object_field_values v ON v.business_object_field_id = s.id
            AND {effective("v")}
        WHERE strpos(lower(d.label), lower(:search)) > 0 OR
          (d.definition_json ->> 'type' IN ('string','text','enum','integer','biginteger')
           AND strpos(lower(v.value_json #>> '{{}}'), lower(:search)) > 0)
    )
"""

SEARCH_CTES = f"""
    {REFERENCE_CTES}, {BINDINGS}, {NAME_MATCHES}, {SEARCH_WALK},
    matched_sources AS (
        SELECT DISTINCT b.source_id FROM walk w JOIN bindings b ON b.owner = w.node
        UNION
        SELECT sel.source_id FROM selectors sel JOIN business_entity_field_versions d
        ON d.business_entity_field_id = sel.business_entity_field_id AND {effective("d")}
        WHERE sel.active_version_id IS NOT NULL AND strpos(lower(d.label), lower(:search)) > 0
    )
"""


def source_search(alias="s", file_alias="f"):
    return f"""(strpos(lower({alias}.url), lower(:search)) > 0 OR
        strpos(lower({file_alias}.original_name), lower(:search)) > 0 OR
        {alias}.id IN (SELECT source_id FROM matched_sources))"""
