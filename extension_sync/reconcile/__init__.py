"""Read-only workspace audit. No bootstrap, refresh, claim, or replay path."""

from pathlib import Path

from sqlalchemy import text

from extension_sync.reconcile.local import AuditError, Snapshot
from extension_sync.reconcile.objects import Catalog
from extension_sync.reconcile.queue import diagnose
from extension_sync.reconcile.report import summarize
from extension_sync.reconcile.selectors import selectors
from scripts.burbot_sqlite_input import open_sqlite


async def reconcile(sqlite: Path, factory, *, as_of_ms: int | None = None):
    """Read two independent snapshots. The factory must supply a fresh AsyncSession."""
    path = sqlite.resolve(strict=True)
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise AuditError("Use a consistent standalone SQLite backup without a WAL or journal.")
    with open_sqlite(path, immutable=True) as db:
        local = Snapshot(db).load()
        catalog = Catalog(local)
        async with factory() as session:
            if session.get_bind().dialect.name != "postgresql":
                raise AuditError("The configured backend must be PostgreSQL.")
            try:
                await session.execute(
                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                )
                if await session.scalar(text("SHOW transaction_read_only")) != "on":
                    raise AuditError("PostgreSQL did not confirm read-only mode.")
                await catalog.read(session)
                operations, queue = await diagnose(session, catalog, as_of_ms)
                trees = await selectors(session, catalog)
                return build_reports(catalog, operations, queue, trees)
            finally:
                await session.rollback()


def build_reports(catalog, operations, queue, trees):
    local = catalog.local
    details = {
        "workspaceUuid": str(catalog.workspace.id),
        "businessModelId": str(catalog.model.id),
        "schemaRevisionId": catalog.revision,
        "inputIssues": sorted(local.issues, key=lambda x: tuple(map(str, x.values()))),
        "objects": [catalog.describe(key) for key in catalog.keys],
        "operations": operations,
        "selectors": trees,
        "sources": catalog.sources.report(),
        "evidence": sorted(catalog.sources.evidence, key=lambda r: (r["id"], r["status"])),
    }
    return summarize(catalog, details, queue), details
