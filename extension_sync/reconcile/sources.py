"""Workspace Source grants, local keys and provenance. No URL is fetched or reported."""

from collections import defaultdict

from sqlalchemy import select

from extension_sync.models import SyncSourceGrant
from extension_sync.reconcile.local import BATCH, identifier, json_key
from extension_sync.sources import UNAVAILABLE, canonical_source
from monitoring.security import MonitoringError
from sources.schemas.models import Source


def canonical(url):
    if not isinstance(url, str) or not url:
        return None
    try:
        return canonical_source(url)[0]
    except (ValueError, MonitoringError):
        return None


class Sources:
    def __init__(self, snapshot):
        self.local = snapshot
        self.grants = {}
        self.urls = {}
        self.cache = {}
        self.cached_urls = defaultdict(set)
        self.registry_ids = {row["sourceId"] for row in snapshot.cached_registry.get("sources", [])}
        self.rows = []
        self.used = set()
        self.by_key = {}
        self.evidence = []

    async def read(self, session, workspace):
        query = (
            select(Source.id, Source.url, Source.type, Source.state)
            .join(SyncSourceGrant, SyncSourceGrant.source_id == Source.id)
            .where(SyncSourceGrant.workspace_id == workspace.id)
            .order_by(Source.id)
        )
        async for row in await session.stream(query.execution_options(yield_per=BATCH)):
            self.grants[str(row.id)] = row
            if row.url:
                self.urls[row.url] = str(row.id)
        for row in self.local.rows("backend_source_bindings"):
            key = row["local_source_key"]
            self.cache[key] = row["backend_source_id"]
            self.cached_urls[row["canonical_url"]].add(row["backend_source_id"])
            self.record("binding", key, row["canonical_url"], row["source_type"], key)
        for uid, row in sorted(self.local.imports.items()):
            self.record("import", uid, row.get("url"), row.get("type"), json_key("import", uid))
        for item in self.local.objects.values():
            if item.kind == "file_source":
                self.record(
                    "file",
                    item.ref,
                    item.values.get("url"),
                    item.values.get("fileType"),
                    json_key("file", item.ref),
                )
                if url := item.values.get("sourcePageUrl"):
                    self.record("filePage", item.ref, url, "HTML")
            elif not item.kind and item.payload.get("sourceUrl"):
                self.record("object", item.ref, item.payload["sourceUrl"], "HTML")
        for obj in self.local.objects.values():
            if not obj.kind:
                for entries in (obj.payload.get("evidence") or {}).values():
                    for entry in entries:
                        self.citation(obj.ref, entry)
        for uid, row in sorted(self.local.target_evidence.items()):
            self.citation(uid, row)
        for uid, row in sorted(self.local.evidence.items()):
            if row.get("pageUrl"):
                self.record("evidence", uid, row["pageUrl"], "HTML")

    def citation(self, uid, entry):
        if entry.get("sourceId") and entry["sourceId"] not in self.local.imports:
            self.evidence.append({"id": identifier(uid), "status": "IMPORT_SOURCE_MISSING"})
        if entry.get("kind") == "source_reference":
            info = entry.get("provenance") or {}
            self.record("citation", uid, info.get("url"), info.get("source_type", "HTML"))

    def valid(self, key):
        row = self.grants.get(str(key))
        return row is not None and row.state not in UNAVAILABLE

    def record(self, origin, uid, url, kind, key=None):
        normalized = canonical(url)
        cached = self.cache.get(key)
        remote = self.urls.get(normalized)
        found = cached or remote
        if cached and cached not in self.grants:
            status = "SOURCE_GRANT_MISSING"
        elif url and not normalized:
            status = "SOURCE_URL_INVALID"
        elif cached and normalized and remote != cached:
            status = "SOURCE_BINDING_CONFLICT"
        elif not found:
            status = "SOURCE_BINDING_MISSING"
        elif not self.valid(found):
            status = "SOURCE_UNAVAILABLE"
        elif kind and self.grants[found].type != kind:
            status = "SOURCE_TYPE_MISMATCH"
        else:
            status = "EXACT_MATCH" if cached or not key else "SOURCE_CACHE_MISSING"
            self.used.add(found)
            if key:
                self.by_key[key] = found
        # Some local keys contain complete URLs including query parameters.
        self.rows.append(
            {
                "origin": origin,
                "localId": identifier(uid),
                "sourceId": identifier(found),
                "status": status,
            }
        )
        return found if status in {"EXACT_MATCH", "SOURCE_CACHE_MISSING"} else None

    def resolve(self, value, *, coordinator=False):
        if not isinstance(value, str):
            return None
        if coordinator:
            if value in self.registry_ids:
                return value
            ids = set(self.cached_urls.get(canonical(value), ()))
            if value in self.cache:
                ids.add(self.cache[value])
            return next(iter(ids)) if len(ids) == 1 else None
        if value in self.grants:
            return value if self.valid(value) else None
        if value in self.cache or value in self.by_key:
            return self.by_key.get(value)
        key = self.urls.get(canonical(value))
        return key if self.valid(key) else None

    def report(self):
        for key in sorted(self.grants.keys() - self.used):
            self.rows.append(
                {"origin": "grant", "localId": None, "sourceId": key, "status": "SERVER_ONLY"}
            )
        return sorted(
            self.rows,
            key=lambda r: (r["origin"], r["localId"] or "", r["sourceId"] or "", r["status"]),
        )
