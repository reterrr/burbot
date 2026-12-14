"""Deterministic, value-free audit outputs."""

import json
import os
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile

from extension_sync.reconcile.local import AuditError, identifier
from extension_sync.reconcile.values import EQUAL


def summarize(catalog, details, queue):
    objects = details["objects"]
    fields = Counter(f["status"] for obj in objects for f in obj["fields"])
    kinds = {}
    for obj in objects:
        kinds.setdefault(obj["objectType"], Counter())[obj["status"]] += 1
    selector_issues = Counter(issue for s in details["selectors"] for issue in s["issues"])
    local = catalog.local
    blockers = {
        "inputIssues": len(details["inputIssues"]),
        "identityGaps": sum(obj["bindingStatus"] != "EXACT_MATCH" for obj in objects),
        "cacheConflicts": sum(obj["cacheStatus"] == "CONFLICT" for obj in objects),
        "schemaGaps": sum(not obj["schemaCompatible"] for obj in objects),
        "fieldGaps": sum(
            count for status, count in fields.items() if status not in EQUAL | {"NOT_COMPARED"}
        ),
        "queuePending": queue["pending"],
        "sourceGaps": sum(
            s["status"] not in {"EXACT_MATCH", "SERVER_ONLY"} for s in details["sources"]
        ),
        "selectorGaps": sum(
            bool(s["issues"]) or s["status"] != "EXACT_MATCH" for s in details["selectors"]
        ),
        "evidenceGaps": sum(s["status"] != "EXACT_MATCH" for s in details["evidence"]),
        "unassignedModelObjects": sum(catalog.unassigned.values()),
        "workspaceDisabled": int(not queue["workspaceEnabled"]),
        "commitUnavailable": int(not queue["canCommit"]),
    }
    return {
        "format": 1,
        "workspaceUuid": str(catalog.workspace.id),
        "businessModelId": str(catalog.model.id),
        "schemaRevisionId": catalog.revision,
        "sqliteVersion": local.report.sqlite["userVersion"],
        "localRevision": local.report.sqlite.get("workspaceRevision"),
        "cachedRevisionId": identifier(local.link.get("schema_revision_id")),
        "bindings": {
            "server": sum(map(len, catalog.bindings.values())),
            "cached": len(local.cache),
            "cacheStatuses": Counter(o["cacheStatus"] for o in objects),
        },
        "roots": Counter(o["bindingStatus"] for o in objects if not o["nested"]),
        "nested": Counter(o["bindingStatus"] for o in objects if o["nested"]),
        "byType": kinds,
        "unassignedModelObjects": catalog.unassigned,
        "fields": fields,
        "queue": queue,
        "selectors": Counter(s["status"] for s in details["selectors"]),
        "selectorIssues": selector_issues,
        "sources": Counter(s["status"] for s in details["sources"]),
        "evidence": Counter(s["status"] for s in details["evidence"]),
        "blockers": {k: v for k, v in blockers.items() if v},
        "readiness": "REVIEW_REQUIRED" if any(blockers.values()) else "NO_DETECTED_BLOCKERS",
    }


def markdown(summary):
    q = summary["queue"]

    def yes_no(flag):
        return "Yes" if flag else "No"

    def counts(values):
        return ", ".join(f"`{key}` {values[key]}" for key in sorted(values)) or "None"

    lines = [
        "# Burbot workspace reconciliation",
        "",
        f"**{summary['readiness']}** · SQLite v{summary['sqliteVersion']} · "
        f"workspace `{summary['workspaceUuid']}` · model {summary['businessModelId']} · "
        f"server revision {summary['schemaRevisionId']} · "
        f"cached revision {summary['cachedRevisionId']}",
        "",
        "## Migration blockers",
        "",
        counts(summary["blockers"]),
        "",
        "Counts can overlap. An audit never authorizes a migration.",
        "",
        "## Identity and nested records",
        "",
        "| Workspace bindings | Count |",
        "| --- | ---: |",
        f"| PostgreSQL | {summary['bindings']['server']} |",
        f"| Cached in SQLite | {summary['bindings']['cached']} |",
        "",
        "Root bindings — " + counts(summary["roots"]),
        "",
        "Nested bindings — " + counts(summary["nested"]),
        "",
        "| Object type | Comparison outcomes |",
        "| --- | --- |",
        *[f"| {k} | {counts(v)} |" for k, v in sorted(summary["byType"].items())],
        "",
        "Unassigned model inventory — " + counts(summary["unassignedModelObjects"]),
        "",
        "## Effective field values",
        "",
        counts(summary["fields"]),
        "",
        "## Continuous Sync",
        "",
        "| Stored configuration | Result |",
        "| --- | --- |",
        f"| Continuous mode | `{q['mode']}` |",
        f"| Server workspace enabled | {yes_no(q['workspaceEnabled'])} |",
        f"| Server allows commits | {yes_no(q['canCommit'])} |",
        f"| Backend origin saved | {yes_no(q['originPresent'])} |",
        f"| Registry cached | {yes_no(q['registryPresent'])} |",
        "",
        "Outbox statuses — " + counts(q["statuses"]),
        "",
        f"**Queued with zero attempts** — {q['zeroAttemptQueued']}. "
        f"**Eligible for automatic claim among them** — {q['zeroAttemptEligible']}.",
        "",
        f"Claim checks use {q['evaluatedAtMs']} ms since the Unix epoch (`{q['clock']}`).",
        "",
        "Observed claim gates for these operations — " + counts(q["zeroAttemptGates"]),
        "",
        "Blocking predecessor statuses — " + counts(q["zeroAttemptPredecessors"]),
        "",
        "Potential problems after claim for these operations — " + counts(q["zeroAttemptIssues"]),
        "",
        "Server receipts for the outbox — " + counts(q["receiptStatuses"]),
        "",
        "Pending preparation and dispatch issues — " + counts(q["pendingIssues"]),
        "",
        "Pending dependencies — " + counts(q["dependencyStatuses"]),
        "",
        "Recorded response codes — " + counts(q["lastCodes"]),
        "",
        "A claim writes a lease. Finish counts consecutive outcomes and manual retry resets "
        "the count. A missing dependency can delay successors for that identity. It does not "
        "explain unrelated eligible rows. Firefox settings, credentials, alarms, "
        "network reachability and live coordinator execution require runtime evidence.",
        "",
        "## Sources, SelectorTrees and evidence",
        "",
        "Sources — " + counts(summary["sources"]),
        "",
        "Selector UUIDs — " + counts(summary["selectors"]),
        "",
        "Selector issues — " + counts(summary["selectorIssues"]),
        "",
        "Evidence — " + counts(summary["evidence"]),
        "",
        "## Next steps",
        "",
        "1. Verify workspace and schema revisions. Review disputed identities and owners before "
        "field differences. Retain all unmatched records.",
        "2. Check Firefox settings and the SQLite service. Inspect the first blocked predecessor, "
        "cache gaps and receipt evidence before considering any retry.",
        "3. Verify granted Sources, historical versions and original snapshot references. "
        "Preserve missing evidence for investigation.",
        "4. Review the per-ID JSON and repeat on aligned snapshots before deciding on a cutover.",
    ]
    return "\n".join(lines) + "\n"


def write_reports(output: Path, sqlite: Path, summary, details):
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    files = {
        "reconciliation-details.json": details,
        "reconciliation-report.md": markdown(summary),
        "reconciliation-summary.json": summary,
    }
    for name in files:
        dest = output / name
        if dest.is_symlink() or (dest.exists() and dest.samefile(sqlite)):
            raise AuditError("Unsafe output path. Use a separate report directory.")
    for name, data in files.items():
        with NamedTemporaryFile(mode="w", dir=output, encoding="utf-8", delete=False) as handle:
            if isinstance(data, str):
                handle.write(data)
            else:
                json.dump(
                    data, handle, sort_keys=True, ensure_ascii=True, allow_nan=False, indent=2
                )
                handle.write("\n")
        os.replace(handle.name, output / name)
