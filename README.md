# Burbot

## Business Collections

The business DSL supports `List(T)` through universal, ordered, bitemporal
collections. Scalar/enum values, BusinessObject references, and Source references
share the same container and item storage. See [Collections](docs/collections.md)
for declarations, canonical-value semantics, guarded APIs, migrations, and real
PostgreSQL verification commands.

Canonical values record the active field definition used for validation in
`validated_against_field_version_id`. See [Value validation](docs/field-value-validation.md)
for history semantics, migration/backfill, and service verification.

## Sources / Acquisition — Layer 2

The root API serves Layer 2 at `/sources`, using the same database as the business
layer. It includes source/file registration, metadata, schedules, warnings, and
versioned tracking of concrete business object fields. Clients manage these bindings
directly; entity-field tracking and source/object links are internal and automatic.
Changes append SCD Type 2 snapshots, with history and optimistic version checks.
`SourcesService` uses `AsyncSession` directly. See [Sources service](docs/sources.md)
for the contract, API, Layer 3 observation boundary and verification commands.

## Database migrations

Copy the example environment file and start PostgreSQL:

```bash
cp .env.example .env
docker compose up -d db
```

Install dependencies and generate revisions with Alembic from the registered models:

```bash
python -m pip install -e '.[dev]'
mkdir -p migrations/versions
python -m alembic revision --autogenerate --version-path migrations/versions -m "describe the schema change"
```

Review the generated revision and then apply it:

```bash
python -m alembic upgrade head
```

Useful inspection and rollback commands:

```bash
python -m alembic current
python -m alembic history
python -m alembic check
python -m alembic downgrade -1
```

The Sources implementation supplies ORM models and model registration; it does not
include a handwritten Alembic revision or change the database on application startup.

## Automatic Source Monitoring

A Prefect 3 scheduler, PostgreSQL queue and Firefox Browser Agent automate
checks of public HTML Sources. A controlled local installation can opt in to
trusted enrollment. Setup and verification commands are in the monitoring
guide. [Source monitoring](docs/monitoring.md)

The operator review API groups attention by source and reads pinned checks and
field evidence. [Monitoring Review Workspace API](docs/monitoring-workspace.md)

## Firefox workspace identities

The Burbot business schema and workspace identity API connect the Firefox
extension to Business Layer definitions, objects, selectors and reviewed
commits. [Schema bootstrap and workspace setup](docs/extension-sync.md)

Use the [read-only reconciliation CLI](docs/reconciliation.md) to compare a
committed Firefox backup with PostgreSQL and diagnose the Continuous Sync queue.

## One-time Firefox SQLite import

Use the [SQLite seeder](docs/sqlite-seed.md) to preview and import an existing
Firefox database into the registered Burbot PostgreSQL schema.
