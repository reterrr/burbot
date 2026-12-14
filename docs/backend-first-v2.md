# Backend-first v2 foundation (opt-in)

This milestone adds **read-only** HTTP access to canonical objects for a freshly
provisioned Burbot workspace. It does **not** migrate, repair or replay any
historical SQLite rows. The legacy Firefox client remains the default.

## Schema update (review before applying)

`extension_sync/manifest.json` retains legacy Geography `value` and adds
optional `name`, `terytCode` and `nutsCode` fields for structured v18 data.
No existing field, enum or canonical value is deleted or overwritten.

Review the prospective schema diff first:

```bash
python -m extension_sync bootstrap
```

Only after an explicit review, on the intended environment:

```bash
python -m extension_sync bootstrap --apply --expected-revision CURRENT_REVISION_ID
```

Use the **current** server revision returned by the preview, not the revision
from an old SQLite snapshot. Schema registration creates a new revision; it does
not mutate historical field values. Existing workspaces share the same model
revision, so verify their compatibility before applying. This PR does not run
bootstrap against any database.

## Fresh workspace (no historical adoption)

First start the extension SQLite service with a **new file and Firefox profile**,
then obtain that file's workspace UUID from its local API. Do not copy the
legacy database or old browser settings. From the extension repo:

```bash
BURBOT_DB_PATH=./data/burbot-v2.sqlite npm run db
curl -fsS http://127.0.0.1:8765/backend-sync | jq -r '.workspaceUuid'
```

The service uses fixed loopback ports 8765/8766 in the legacy client; stop the
old local service before starting the isolated one. Back up the legacy database
independently. The Git tag by itself is **not** a data backup.

Provision the **new** UUID from an administrator shell using the backend's
configured PostgreSQL (no `--bind-existing` grant):

```bash
python -m extension_sync provision NEW_WORKSPACE_UUID --create --commit
```

Store the issued token in the new Firefox profile's Backend synchronization
options. An empty workspace has no bindings; it deliberately does not inherit
other workspaces' objects, Sources, SelectorTrees, receipts or grants.
Authentication uses the existing per-workspace bearer token. A shared business
model and PostgreSQL instance do not imply shared workspace visibility.

## Read API

All endpoints are under `/api/v1/extension-sync` and require the existing
`Authorization: Bearer <workspace-token>` header.

- `GET /schema` — current entity/field definitions and revision metadata.
- `GET /objects?entity=project&limit=50&cursor=123&search=phrase` — paginated
  workspace-bound active objects. `entity` is a manifest local type;
  `limit` ranges 1–100. `cursor` is the canonical BIGINT ID as a **string**.
  Search matches external identities or effective field JSON text, not
  unbound objects. It is an initial diagnostic search, **not** a full-text
  search index.
- `GET /objects/123` — details by canonical ID, only when that ID has a
  binding in the authenticated workspace; otherwise 404.

List responses:

```json
{
  "workspaceUuid": "<uuid>",
  "schemaRevisionId": "30",
  "items": [],
  "nextCursor": null
}
```

Each item uses the existing `ResolvedBusinessObject` transport contract:
`identity`, canonical object and entity IDs, `schemaRevisionId`,
`objectFields` keyed by persistent keys, typed `value`, `valueId`,
`fieldVersionId`, `businessObjectFieldId`, and `collectionRevision`.
Reference values are canonical object IDs as strings. Nested objects include
their parent identity via `identity.target` and any canonical owner fields.

Pagination is ordered by immutable canonical object ID, but changes between
requests are not snapshot-isolated. For exact snapshot guarantees a later
milestone must add a snapshot read contract.

Security/invariants: read queries filter `workspace_id`, model ID, active
object state, and only registered entity types before hydrating values. They
never return all objects in a model merely because the token grants access
to its schema. Unbound and other-workspace objects remain invisible.
Historical SQLite caches are never consulted.

## Verification

With a disposable PostgreSQL test database configured in
`COLLECTIONS_TEST_DATABASE_URL` (see existing test setup):

```bash
python -m pytest -q tests/test_extension_sync_postgres.py
```

The read API is a foundation only. Current sidepanel data access and local
`Import → View → Commit` remain unchanged. The next milestone integrates a
new UI flow and direct server commits with its own outbox. Do **not** switch
the existing production UI to this mode yet.
