"""Read the same projections as the offline seeder, without entering its write path."""

import hashlib
import json
import re
from collections import defaultdict
from decimal import Decimal
from uuid import UUID

from extension_sync.contracts import Identity
from extension_sync.identity import external_key
from extension_sync.schema import DEFINITIONS, local_type
from extraction.schemas.selector_tree import SENSITIVE_TEXT
from scripts.burbot_sqlite_input import NESTED, LocalObject, Report, Workspace, reject_constant

BATCH = 200
NESTED_TABLES = {
    "geographies",
    "operator_contacts",
    "financing_rules",
    "document_requirements",
    "file_sources",
    *(f"workspace_state.{name}" for name in NESTED.values()),
}


class AuditError(Exception):
    """Only fixed, non-sensitive diagnostics may be passed to the CLI."""


def identifier(value):
    """Never expose arbitrary URLs, free text or credential-like strings as IDs."""
    if value is None:
        return None
    raw = str(value)
    if (
        re.fullmatch(r"[\w.:-]{1,200}", raw)
        and not SENSITIVE_TEXT.search(raw)
        and not re.fullmatch(r"[a-zA-Z0-9_-]{43}", raw)
    ):
        return raw
    return "sha256-" + hashlib.sha256(raw.encode()).hexdigest()[:16]


def json_key(*parts):
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def decode_key(value):
    """Decode JS identityKey / Python external_key, including non-ASCII IDs."""
    key = json.loads(value)
    if (
        not isinstance(key, list)
        or len(key) != 3
        or not isinstance(key[0], str)
        or not key[0]
        or ((key[1] is None) != (key[2] is None))
        or any(v is not None and (not isinstance(v, str) or not v) for v in key)
    ):
        raise ValueError("Invalid external identity")
    return tuple(key)


def contract_key(item):
    target = {"kind": item.kind, "id": item.local_id} if item.kind else None
    return external_key(Identity(localObjectId=item.owner, localType=item.root_type, target=target))


def public_key(key):
    return [identifier(part) for part in key]


def object_json(raw):
    data = json.loads(raw, parse_float=Decimal, parse_constant=reject_constant)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


class Snapshot(Workspace):
    """Committed state and projections plus workspace-scoped sync bookkeeping."""

    parse_record = staticmethod(object_json)

    def __init__(self, db):
        super().__init__(db, Report(apply=False))
        self.duplicates = set()
        self.issues = []

    def rows(self, table):
        if table not in self.tables:
            return
        quoted = '"' + table.replace('"', '""') + '"'
        query = f"SELECT * FROM {quoted}"
        args = ()
        if table.startswith("backend_") and table != "backend_workspace_identity":
            query += " WHERE workspace_uuid = ?"
            args = (self.link["workspace_uuid"],)
        if table == "backend_sync_operations":
            query += " ORDER BY local_revision, rowid"
        if table in ("financing_rules", "document_requirements"):
            query += " ORDER BY position, row_key"
        cursor = self.db.execute(query, args)
        while batch := cursor.fetchmany(BATCH):
            for row in batch:
                yield dict(row)

    def index(self, table, rows, *, key="id"):
        if table not in NESTED_TABLES and table not in (
            "workspace_objects",
            "workspace_state.objects",
        ):
            return super().index(table, rows, key=key)
        result = {}
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get(key), str) or not row[key]:
                self.report.add("failed", table, reason="MISSING_LOCAL_ID")
                continue
            scoped = (str(row.get("objectId")), row[key]) if table in NESTED_TABLES else row[key]
            if scoped in result:
                self.duplicates.add((table, scoped))
                self.report.add("conflict", table, row[key], "DUPLICATE_LOCAL_ID")
            else:
                result[scoped] = row
        return result

    def nested(self, table, kind, payload):
        owner, child = str(payload.get("objectId") or ""), payload.get("id")
        if not isinstance(child, str) or not child:
            self.report.add("failed", table, reason="MISSING_LOCAL_ID")
            return
        root = self.objects.get((owner, None, None))
        item = LocalObject(
            table, owner, root.root_type if root else "unknown", payload, dict(payload), kind, child
        )
        if item.key in self.objects:
            self.duplicates.add((table, (owner, child)))
        self.objects[item.key] = item

    def ambiguous(self, item):
        scoped = (item.owner, item.ref) if item.kind else item.owner
        collection = NESTED[item.kind] if item.kind else "objects"
        return any(
            (name, scoped) in self.duplicates
            for name in (item.table, "workspace_state." + collection)
        )

    def load(self):
        # The shared reader indexes these two singleton tables. Load only their one row.
        self.tables = {
            r[0] for r in self.db.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        links = list(self.rows("backend_workspace_identity"))
        if len(links) != 1 or links[0].get("id") != 1:
            raise AuditError("Expected one linked SQLite workspace (id 1).")
        self.link = links[0]
        self.read()
        if self.workspace_uuid != UUID(self.link["workspace_uuid"]):
            raise AuditError("Workspace identity changed.")
        if self.state and self.state.get("revision") != self.report.sqlite["workspaceRevision"]:
            raise AuditError("SQLite state and workspace revisions disagree.")
        self.cached_registry = json.loads(self.link.get("registry_json") or "{}") or {}
        for key, expected in (
            ("workspaceUuid", str(self.workspace_uuid)),
            ("businessModelId", self.link.get("business_model_id")),
        ):
            if expected and self.cached_registry.get(key, expected) != expected:
                raise AuditError("Cached registry and SQLite workspace scope disagree.")
        self.cache = {}
        for row in self.rows("backend_object_bindings"):
            try:
                key = decode_key(row["identity_key"])
                if key in self.cache:
                    self.issues.append({"code": "AMBIGUOUS_CACHE_KEY", "identity": public_key(key)})
                    self.cache[key] = {}
                else:
                    self.cache[key] = row
            except (TypeError, ValueError):
                self.issues.append({"code": "INVALID_CACHE_KEY"})
        self.cached_slots = {}
        for row in self.rows("backend_object_field_bindings"):
            try:
                key = decode_key(row["identity_key"])
                slot = object_json(row["slot_json"])
                self.cached_slots[key, row["persistent_key"]] = (
                    row["business_object_field_id"],
                    slot.get("fieldVersionId"),
                    slot.get("valueId"),
                    slot.get("collectionRevision"),
                )
            except (TypeError, ValueError):
                self.issues.append({"code": "INVALID_CACHE_SLOT"})
        self.cached_fields = {
            (row["business_entity_id"], row["persistent_key"]): row
            for row in self.rows("backend_field_bindings")
        }
        self.cached_entities = {
            e["localType"]: e
            for e in self.cached_registry.get("entities", [])
            if e.get("localType") in DEFINITIONS
        }
        self.registry_fields = {
            (kind, f["persistentKey"]): f
            for kind, entity in self.cached_entities.items()
            for f in entity.get("fields", [])
        }
        self.import_keys = defaultdict(list)
        for key, source in self.imports.items():
            if source.get("importKey"):
                self.import_keys[source["importKey"]].append(key)
        for entry in self.report.entries:
            if (
                entry["status"] in {"failed", "conflict"}
                or entry.get("reason") == "UNSUPPORTED_OBJECT_TYPE"
            ):
                reason = entry.get("reason", "")
                self.issues.append(
                    {
                        "code": reason if re.fullmatch("[A-Z_]+", reason) else "INVALID_PROJECTION",
                        "table": identifier(entry["input"]),
                        "id": identifier(entry.get("localId")),
                    }
                )
        if self.report.sqlite["userVersion"] > 18:
            self.issues.append({"code": "UNSUPPORTED_SQLITE_VERSION"})
        if "backend_sync_operations" not in self.tables:
            self.issues.append({"code": "QUEUE_UNAVAILABLE"})
        return self

    def local_values(self, item):
        values = dict(item.values)
        if item.entity_type == "operator":
            for old, new in (("adres", "address"), ("telefon", "phone")):
                if old in values:
                    values.setdefault(new, values[old])
                    values.pop(old)
        if item.kind:
            values[local_type(item.root_type) + "_owner"] = item.owner
        if item.kind == "document" and values.get("original_file_source_id"):
            original = values["original_file_source_id"]
            related = values.get("source_file_source_ids") or []
            if isinstance(related, list) and original not in related:
                values["source_file_source_ids"] = [*related, original]
        if item.kind == "file_source" and values.get("source") is None:
            refs = self.import_keys.get(values.get("sourceImportKey"), [])
            if len(refs) == 1:
                values["source"] = json_key("import", refs[0])
            elif values.get("sourceImportKey"):
                values["source"] = values["sourceImportKey"]
        return values
