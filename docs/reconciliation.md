# Read-only Firefox workspace reconciliation

This operator command compares a committed Firefox SQLite workspace with the
currently effective Burbot Business Layer values. It has no apply, repair,
refresh, claim or replay mode. It neither contacts Firefox nor fetches pages.

## Run

Use the backend environment (Python 3.13 or 3.14 and `pip install -e .`).
Configure the usual async PostgreSQL `DCKR_DATABASE_URL` using the environment
or backend `.env`. Prefer a reader role with SELECT privileges on the
existing sync, business, Source and extraction tables. No workspace bearer
token is needed. Use a host and database you have verified independently.
The browser's HTTP origin cannot prove which PostgreSQL database it uses.

Use a self-contained, **stationary** backup of the committed workspace.
A filesystem copy of a live main file may omit committed WAL changes.
Use an existing SQLite backup or take a consistent one with SQLite's backup
API. Keep drafts and the source files untouched. Do not start the extension
service for inspection, since startup can migrate the file.

```sh
python -m extension_sync.reconcile \
  --sqlite /path/to/backup.sqlite \
  --output ./migration-audit
```

The current integration targets SQLite v18. Its singleton
`backend_workspace_identity` must identify an existing server workspace
attached to the registered `burbot` model. A missing namespace, conflicting
model ID or inconsistent state revision stops the audit. No fallback
namespace is guessed. Disabled server workspaces can still be diagnosed.

SQLite uses `mode=ro`, `immutable=1`, query-only mode, trusted schema off and
a read transaction. Nonempty WAL and rollback journals are rejected.
PostgreSQL uses a fresh repeatable-read, read-only transaction, verifies
`transaction_read_only` and rolls back even on success. Bindings, objects,
receipts and selector graphs are read in batches. The portable state JSON,
identity and field indexes, and report rows still require memory proportional
to the workspace. Large file blobs are never loaded.

The two databases have independent snapshots. Prefer aligned backups taken
during a quiet period. Effective PostgreSQL data is read at the transaction
time. For queue due times and leases, pass `--as-of-ms UNIX_MILLISECONDS`
for the time of the SQLite backup. The deterministic default uses the latest
stored outbox create/update or workspace sync timestamp (zero if unavailable).
A claim does not advance that timestamp. Do not infer a live lease from an
old backup without checking the observation time.

## Output

A successful run exits 0 even when differences exist. Input, connection,
scope or output errors return nonzero. Read only a completed run's reports.
Rerunning replaces the three named files in the chosen directory.

| File | Purpose |
| --- | --- |
| `reconciliation-summary.json` | Scope, schema revisions, counts, blockers and readiness |
| `reconciliation-details.json` | Per-identity fields and revisions, outbox records, Sources, selector versions, evidence and input problems |
| `reconciliation-report.md` | Human summary, observed claim gates and investigation order |

Reports contain identifiers and diagnostics. They omit business values,
URLs, tokens, raw errors, payloads, free-text messages, selectors' locator
contents and evidence text. URL-like, free-text and credential-shaped IDs
are replaced with a short SHA-256 fingerprint. Store even redacted reports
privately. The following example lists conflicts without opening raw data.

```sh
jq '.objects[] | select(.status != "EXACT_MATCH" or .equivalent != true)
    | {identity, status, issues, businessObjectId}' \
  migration-audit/reconciliation-details.json
```

`REVIEW_REQUIRED` means at least one blocker was found. Counts overlap.
`NO_DETECTED_BLOCKERS` is limited to the inspected state. Neither status
authorizes a cutover. Root and nested totals count binding results, while
`byType` also reflects schema incompatibility.

## Identity and field results

The authority is the existing server key
`[rootLocalId, targetKindOrNull, targetIdOrNull]` within this workspace
and model. A root's type must match its registered entity. The alias
`nabor` uses the existing Recruitment mapping. Nested target kinds are
`operator_assignment`, `operator_contact`, `geography`, `funding`,
`service_category`, `file_source` and `document`. The latter two business
types are DocumentFile and DocumentRequirement. Funding and document keys
come from `payload_json.id`. Their projection positions are recorded
separately. Assignment pairs use the serialized ID first and the seeder's
owner/operator key for join-only rows. Geography uses `legacy_id`.
A v18 official name and codes cannot be silently equated to legacy `value`.
The historical evidence field stays intact.

Only external bindings in this workspace are compared. Objects with no
binding anywhere are counted separately by registered entity under
`unassignedModelObjects`. Objects bound exclusively to other workspaces
are excluded. Missing cache entries do not prevent server reconstruction.

| Binding or object status | Interpretation |
| --- | --- |
| `EXACT_MATCH` | Stable identity and entity match. Check fields and `equivalent` separately. |
| `LOCAL_ONLY` | No exact scoped server key. No creation is implied. |
| `SERVER_ONLY` | A scoped server binding or selector lacks its local counterpart. For Sources this means an unused grant. Keep it. |
| `AMBIGUOUS` | Duplicate local identity or multiple server keys decoding to one tuple. No target is selected. |
| `IDENTITY_CONFLICT` | Wrong entity, model contract or external key encoding. |
| `ARCHIVED` | The bound canonical record is archived. |
| `PARENT_UNRESOLVED` | A child or selector lacks an exact local and server root. |
| `OWNER_MISSING`, `OWNER_CONFLICT` | The bound child's owner reference is absent, disagrees or names multiple owners. Do not use it as a resolved reference. |
| `SCHEMA_MISMATCH` | Missing entity or slot, incompatible type, cardinality, value or revision. Inspect the individual issues. |

Cache status is `MATCH`, `MISSING`, `UNBOUND` (no cached object ID) or
`CONFLICT` (cached object, type or status disagrees). `CACHE_CONFLICT`
blocks reliance on the cache. To investigate disputed identities, verify
the original workspace, immutable tuple, entity, owner chain, active status
and historical provenance with the data owner. Compare names, NIP, URLs or
import keys only as hints. Preserve both records until explicit approval
through the existing binding workflow. Never reassign a key based on a hint.

| Field status | Interpretation |
| --- | --- |
| `EQUIVALENT` | Equal validated values with the same representation. |
| `REPRESENTATION_ONLY` | Equal after exact Decimal, timezone, enum alias, boolean or reference normalization. |
| `VALUE_DIFFERENT` | Valid but unequal. For lists, check counts, ordered reference IDs and `orderOnly`. |
| `LOCAL_MISSING`, `SERVER_MISSING`, `BOTH_MISSING` | Missing key or absent effective value ID. An explicit null is present. Empty controls follow the extension's null conversion. Untouched fields absent on both sides are usually omitted. |
| `UNRESOLVED_REFERENCE` | A target is absent, ambiguous, archived, outside scope or unavailable. Check the side-specific issue. |
| `NOT_COMPARED` | No usable canonical object for this field. |
| `SCHEMA_MISMATCH` | The registry, slot or validated value is incompatible. Decimal scale and precision violations are never rounded away. |

`equivalent` is null when identity or schema prevents a conclusion.
Cross-entity and nested references use resolved IDs. A Recruitment funding
category may come from its Project only when both sides agree on that
Project. The seeder's legacy original document file is included once after
the ordered list when absent. Missing fields are never filled with defaults.
`SCHEMA_REVISION_CHANGED`, `REGISTRY_REVISION_CHANGED`,
`ENTITY_REVISION_CHANGED` and `FIELD_REVISION_CHANGED` identify stale
model, registry, entity and field metadata. `revisionMismatch` marks a
stale field or slot. `cachedHeadChanged` marks stale value or collection
heads. `validatedAgainstFieldVersionId` is historical and can legitimately
differ from the active field version. `FIELD_UNAVAILABLE`,
`UNMAPPED_LOCAL_FIELD` and `ALIASED_VALUES_DIFFER` indicate missing
definitions, undeclared root keys and conflicting aliases.

Resolve `inputIssues` against the original backup before interpreting affected rows.

| Input issue | Check |
| --- | --- |
| `MISSING_LOCAL_ID`, `DUPLICATE_LOCAL_ID`, `DUPLICATE_OWNER_OPERATOR_PAIR` | Stable IDs, owner scope and uniqueness of operator assignments |
| `INVALID_PROJECTION`, `INVALID_NESTED_PAYLOAD`, `INVALID_OBJECT_VALUES`, `UNSUPPORTED_OBJECT_TYPE` | Serialized fields, nested payload structure, IDs and declared types |
| `PROJECTION_DIFFERS_FROM_STATE`, `PROJECTED_REFERENCE_DIFFERS`, `PROJECTED_OPERATOR_ROLE_DIFFERS` | Differences between the serialized state and its SQLite projections |
| `SQLITE_FOREIGN_KEY_VIOLATION`, `UNRESOLVED_SQLITE_REFERENCE` | Missing SQLite relationship endpoints |
| `GROUP_OWNER_UNRESOLVED`, `GEOGRAPHY_GROUP_OWNER_MISMATCH`, `GEOGRAPHY_DICTIONARY_MISMATCH` | Geography group, parent and historic dictionary integrity |
| `INVALID_CACHE_KEY`, `AMBIGUOUS_CACHE_KEY`, `INVALID_CACHE_SLOT`, `ORPHAN_CACHE_ENTRY` | Malformed, duplicate or unreferenced local cache entries |
| `INVALID_SERVER_KEY` | A scoped server binding cannot be decoded losslessly |
| `UNSUPPORTED_SQLITE_VERSION`, `QUEUE_UNAVAILABLE` | Newer schema or unavailable outbox. Coverage is incomplete. |

## Continuous Sync investigation

The audit mirrors `scripts/db/continuous-sync.mjs`,
`src/shared/backend-sync/continuous.ts` and
`src/background/continuous-sync.ts`. Check the following in order.

1. Compare `mode`, the stored origin and registry, workspace enablement and
   commit permission. `OFF` means continuous mode is null. `PAUSED` still
   enqueues approved changes and suppresses automatic claims. `ENABLED`
   permits automatic claims when the browser settings and origin match.
2. Check `zeroAttemptQueued`, `zeroAttemptGates`, `zeroAttemptPredecessors`
   and `firstEligibleOperationId`. `LEGACY_QUEUE` rows have no continuous
   identity. `NON_RUNNABLE_STATUS` excludes finished or review states.
   `CONTINUOUS_OFF`, `CONTINUOUS_PAUSED` and `ORIGIN_MISSING` are configuration
   gates. `WORKSPACE_LEASE` holds all claims during a lease (normally 90 s).
   `NOT_DUE` is a retry delay. `PREDECESSOR_MISSING` or
   `PREDECESSOR_PENDING` blocks a successor. Only a synced predecessor or
   the dedicated Geography schema conflict releases it. Eligible rows are
   considered in local revision and SQLite row order, up to 20 per batch.
3. Distinguish `ACTIVE_LEASE`, `EXPIRED_LEASE`, `FINISHED_ATTEMPT` and
   `UNKNOWN`. Claim writes a lease. Finish counts consecutive outcomes in
   the current status. Release can clear a lease without increasing attempts.
   Manual retry resets selected rows to zero. A zero count alone cannot show
   that no claim occurred.
4. Check `zeroAttemptIssues` separately. Preparation happens **after** claim.
   `RESOLVED` means the coordinator and server agree. `CACHE_MISSING`
   means the server resolves a dependency the local worker cannot use.
   `UNRESOLVED`, `AMBIGUOUS` or `CACHE_CONFLICT` require investigation.
   Parent and field lookups may target the same record. Dependency counts
   count lookups, while `DEPENDENCY_UNRESOLVED` counts affected operations.
   Prepared requests bypass dependency rebuilding.
5. Check receipt status. `MATCH` verifies the workspace, operation and
   canonical commit digest. `ABSENT` means no receipt, which can include a
   no-op. `UNVERIFIABLE` means no usable prepared request for an existing
   receipt. `DIGEST_MISMATCH` means the ID was reused for different content.
   `retrySafe` is deliberately conservative. Only an eligible pending request
   with a matching receipt and no other detected issue is marked idempotent.
   Every other pending operation needs manual review. Never edit the prepared
   request or replay it as part of this audit.
6. For remaining eligible work, inspect Firefox's saved connection and
   permission state locally, without sharing secrets. Check SQLite service
   reachability, startup, post-Commit and online wake events, the 30-second
   alarm and coordinator logs. `UNVERIFIED` means runtime evidence is
   unavailable. No scheduler failure follows from a queue count.

| Stored status | Meaning |
| --- | --- |
| `QUEUED`, `RETRY_PENDING`, `WAITING_DEPENDENCY` | Awaiting claim, transient retry, or missing dependency with backoff |
| `BLOCKED`, `CONFLICT` | Permission, unsupported input or optimistic conflict requiring review |
| `SYNCED` | Local finish recorded success, including no-op resolution |
| `PENDING`, `SYNC_ERROR`, `LOCAL_ONLY` | Legacy pending submission, failed submission or local changes without a request |
| `UNKNOWN` | Unrecognized persisted status or unavailable claim evidence |

| Operation issue | Meaning |
| --- | --- |
| `INVALID_INTENT`, `OPERATION_ID_MISMATCH`, `REQUEST_SCOPE_MISMATCH` | Malformed payload, differing operation UUID, or prepared request inconsistent with workspace, target or revision |
| `OBJECT_BINDING_CHANGED`, `TARGET_UNBOUND`, `IDENTITY_REVIEW_REQUIRED` | Target differs, is unavailable or has no creation authorization in the intent |
| `CREATE_PERMISSION_REQUIRED`, `COMMIT_PERMISSION_REQUIRED`, `WORKSPACE_DISABLED` | Server capability missing or workspace disabled |
| `CACHED_COMMIT_PERMISSION_MISSING` | SQLite registry does not show permission to prepare a commit |
| `FIELD_UNSUPPORTED`, `FIELD_BINDING_CHANGED`, `CANONICAL_VALUE_CHANGED` | Unsupported or read-only field, changed slot/version, or stale optimistic value/collection head |
| `GEOGRAPHY_SCHEMA_CHANGED` | Intent still uses legacy Geography text. Preserve it for review. |
| `DEPENDENCY_UNRESOLVED`, `RECEIPT_CONFLICT` | One or more failed dependency checks or a receipt whose digest cannot be verified |

Schema and reference codes have the same meanings as in the object report.
`lastCode` is restricted to known historical diagnostics. A recorded HTTP
401/403 or token error requires connection or authorization review. Current
credentials, runtime scheduling and network health are outside the snapshots.

## Sources, selectors and evidence

Sources are checked within explicit workspace grants by local key, canonical
URL and type. Fragments are removed, queries retained internally. The scan
covers cached bindings, imports, file and object URLs, citations and selector
pages. No lookup grants access. Server selectors are scoped by their bound
object field. `EXACT_MATCH` for selectors means the UUID exists on both sides.
Inspect all issues and the active and historical version IDs.

| Status or issue | Meaning |
| --- | --- |
| `SOURCE_CACHE_MISSING`, `SELECTOR_CACHE_MISSING` | Granted URL or selector identified but local binding missing |
| `SOURCE_BINDING_MISSING`, `SOURCE_GRANT_MISSING` | No usable Source or cached ID lacks a workspace grant |
| `SOURCE_URL_INVALID`, `SOURCE_UNAVAILABLE`, `SOURCE_TYPE_MISMATCH` | URL fails policy, Source archived/blocked or format differs |
| `SOURCE_BINDING_CONFLICT`, `SELECTOR_CACHE_CONFLICT`, `ORPHAN_CACHE_ENTRY` | Contradictory candidate, stale target or orphaned cache row |
| `TARGET_UNBOUND`, `FIELD_UNRESOLVED`, `SELECTOR_TARGET_MISMATCH` | Missing target identity, missing field slot or wrong server slot |
| `INVALID_SELECTOR`, `SELECTOR_REVISION_CHANGED` | Invalid local graph or stale cached optimistic revision |
| `SELECTOR_DIFFERENT`, `SELECTOR_VERSION_CONFLICT` | Different graph permitted by transition rules, or invalid transition such as modifying approved history |
| `IMPORT_SOURCE_MISSING`, `SNAPSHOT_UNRESOLVED` | Missing cited import, unresolved historical snapshot or missing evaluation snapshot |
| `EVALUATION_MISSING`, `EVALUATION_VERSION_UNRESOLVED`, `EVALUATION_VERSION_CONFLICT` | Local evaluation UUID absent remotely, missing local version or differing server version |

Seeded evaluations keep their UUIDs. Browser captures can have a new server
evaluation UUID, so the audit follows the workspace capture receipt and
checks the version and snapshot Source. An unlinked evaluation alone cannot
establish data loss. This audit does not validate blob bytes, fetch pages,
recreate observations or manufacture snapshots.

## Decision and verification

A later, separately approved migration could refresh caches for unique,
active, scope- and owner-verified exact bindings after rechecking current
revisions. Equivalent values require no business write. Creation, adoption,
overwrites, order changes, deletions, owner changes, grants, queue retries,
selector publication, evidence association and cutover require explicit
review. Retain the original history and both sync mechanisms.

For testing, point `COLLECTIONS_TEST_DATABASE_URL` **only** at a disposable
PostgreSQL database with schema creation and `btree_gist` available. Install
`.[dev]`. The optional cross-repository case uses the extension checkout
with npm dependencies and the monitoring submodule installed.

```sh
BURBOT_RECONCILE_EXTENSION=/path/to/extension python -m pytest -q tests/test_reconcile.py
```
