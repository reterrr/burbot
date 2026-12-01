"""Read the source, field evidence, and tasks at their respective capture boundaries."""

from sqlalchemy import bindparam, or_, select, text
from sqlalchemy.orm import load_only

from extraction.schemas.models import ExtractionRun
from extraction.schemas.selector import Selector
from monitoring.attention import MONITORING_TASKS, OPEN_TASKS
from monitoring.business_context import SEARCH_CTES, source_contexts, source_search, times
from monitoring.captured_fields import captured_fields
from monitoring.check_display import job_display, safe_error_code
from monitoring.evidence_display import comparison_values, extraction_issues, observation_values
from monitoring.models import MonitoringJob, MonitoringJobSelector, SourceCheckRun
from monitoring.presentation import field_presentations, recorded_id, source_record
from monitoring.review import OPEN_REVIEW_STATUSES, recorded_selector
from monitoring.security import MonitoringError
from sources.schemas.api import SourceSnapshotResponse
from sources.schemas.models import SourceSnapshot

SETTLED = ("completed", "failed")


async def check_record(session, source_id, *, check_id=None, completed=False):
    query = (
        select(MonitoringJob, SourceCheckRun)
        .outerjoin(SourceCheckRun, SourceCheckRun.job_id == MonitoringJob.id)
        .options(
            load_only(
                MonitoringJob.claimed_at,
                MonitoringJob.attempt_count,
                MonitoringJob.processing_attempts,
                MonitoringJob.id,
                MonitoringJob.source_id,
                MonitoringJob.created_at,
                MonitoringJob.completed_at,
                MonitoringJob.status,
                MonitoringJob.error_code,
                MonitoringJob.source_snapshot_id,
                MonitoringJob.extraction_run_id,
                MonitoringJob.snapshot_policy,
                MonitoringJob.archive_result,
                raiseload=True,
            )
        )
        .where(
            MonitoringJob.source_id == source_id,
            MonitoringJob.status.in_(("completed",) if completed else SETTLED),
        )
    )
    if check_id is not None:
        query = query.where(MonitoringJob.id == check_id)
    return (
        await session.execute(
            query.order_by(MonitoringJob.created_at.desc(), MonitoringJob.id.desc()).limit(1)
        )
    ).first()


def check_summary(pair):
    if pair is None:
        return None
    job, check = pair
    return {
        "id": job.id,
        "status": job.status,
        "checkedAt": job.completed_at or (check.processed_at if check else None) or job.created_at,
        "changeStatus": check.change_status if check else None,
        "snapshotId": job.source_snapshot_id,
        "extractionRunId": job.extraction_run_id,
        "errorCode": safe_error_code(job.error_code),
        **job_display(job, check),
    }


async def check_history(session, source_id, offset, limit):
    rows = await session.execute(
        select(MonitoringJob, SourceCheckRun)
        .outerjoin(SourceCheckRun, SourceCheckRun.job_id == MonitoringJob.id)
        .where(MonitoringJob.source_id == source_id, MonitoringJob.status.in_(SETTLED))
        .order_by(MonitoringJob.created_at.desc(), MonitoringJob.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [check_summary(pair) for pair in rows]


async def browse_checks(session, *, issue, search, offset, limit):
    filters = ["j.status IN ('completed','failed')"]
    if issue == "failed":
        filters.append("j.status = 'failed'")
    elif issue == "changed":
        filters.append("""(c.change_status IN (
            'CONTENT_CHANGED','STRUCTURE_CHANGED','CONTENT_AND_STRUCTURE_CHANGED')
            OR c.field_results @> '[{"status":"FIELD_CHANGED"}]'::jsonb)""")
    if search:
        filters.append(source_search())
    scope = f"""FROM monitoring_jobs j JOIN sources s ON s.id=j.source_id
        LEFT JOIN stored_files f ON f.id=s.file_id LEFT JOIN source_check_runs c ON c.job_id=j.id
        WHERE {" AND ".join(filters)}"""
    head = f"WITH RECURSIVE {SEARCH_CTES}, " if search else "WITH "
    params = {**times(), "search": search, "offset": offset, "limit": limit}
    rows = (
        await session.execute(
            text(f"""{head} filtered AS (
        SELECT j.id, j.created_at {scope}
        ), page AS (SELECT * FROM filtered ORDER BY created_at DESC, id DESC
                    OFFSET :offset LIMIT :limit)
        SELECT p.id, (SELECT count(*) FROM filtered) AS total FROM (SELECT 1) base
        LEFT JOIN page p ON true ORDER BY p.created_at DESC, p.id DESC"""),
            params,
        )
    ).all()
    ids = [row.id for row in rows if row.id]
    items = []
    if ids:
        from monitoring.presentation import source_query
        from sources.schemas.models import Source

        records = (
            await session.execute(
                select(MonitoringJob, SourceCheckRun)
                .outerjoin(SourceCheckRun, SourceCheckRun.job_id == MonitoringJob.id)
                .where(MonitoringJob.id.in_(ids))
                .order_by(MonitoringJob.created_at.desc(), MonitoringJob.id.desc())
            )
        ).all()
        sources = {
            src.id: {"id": src.id, "url": src.url, "name": name, "state": src.state}
            for src, name in await session.execute(
                source_query().where(Source.id.in_({job.source_id for job, _ in records}))
            )
        }
        items = [
            {**check_summary((job, check)), "source": sources[job.source_id]}
            for job, check in records
        ]
    return {"items": items, "total": rows[0].total, "offset": offset, "limit": limit}


async def workflow_checks(session, ids):
    """The most recent settled check for each workflow's exact source **and** snapshot."""
    from tasks.schemas.models import Workflow

    job = MonitoringJob
    check = SourceCheckRun
    latest = (
        select(job.id)
        .where(
            job.source_id == Workflow.source_id,
            job.source_snapshot_id == Workflow.source_snapshot_id,
            job.status.in_(SETTLED),
        )
        .order_by(job.created_at.desc(), job.id.desc())
        .limit(1)
        .correlate(Workflow)
        .scalar_subquery()
    )
    rows = await session.execute(
        select(Workflow.id, job, check)
        .select_from(Workflow)
        .join(job, job.id == latest)
        .outerjoin(check, check.job_id == job.id)
        .where(Workflow.id.in_(ids))
    )
    return {workflow: check_summary((j, c)) for workflow, j, c in rows}


async def capture_snapshot(session, job):
    if job is None or job.source_snapshot_id is None:
        return None
    snapshot = await session.get(SourceSnapshot, job.source_snapshot_id)
    if snapshot is not None and snapshot.source_id == job.source_id:
        return SourceSnapshotResponse.model_validate(snapshot)
    return None


async def captured_results(session, job, check):
    if not job or not check:
        return {}
    return (await captured_fields(session, [(job, check)]))[job.id]


def task_summary(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "workflowStatus": row["workflow_status"],
        "originCheckId": row["job_id"],
        "snapshotId": row["source_snapshot_id"],
        "checkedAt": row["completed_at"],
        "requiresReview": (
            row["status"] in OPEN_REVIEW_STATUSES and row["workflow_status"] == "active"
        ),
    }


async def linked_tasks(session, source_id, results):
    ids = {row["taskId"] for row in results.values() if recorded_id(row.get("taskId"))}
    if not ids:
        return {}
    query = text(f"SELECT * FROM ({MONITORING_TASKS}) t WHERE source_id = :source AND id IN :ids")
    rows = await session.execute(
        query.bindparams(bindparam("ids", expanding=True)),
        {"source": source_id, "ids": sorted(ids)},
    )
    return {row["id"]: task_summary(row) for row in rows.mappings()}


async def older_tasks(session, source_id, latest_id, offset, limit):
    query = f"""
        FROM ({MONITORING_TASKS}) t WHERE {OPEN_TASKS} AND source_id = :source
        AND job_id IS DISTINCT FROM CAST(:latest AS uuid)
        AND (t.type <> 'review_business_object' OR NOT EXISTS (
            SELECT 1 FROM source_check_runs c
            WHERE c.job_id = CAST(:latest AS uuid)
              AND c.field_results @> jsonb_build_array(jsonb_build_object('taskId', t.id))
        ))
    """
    params = {"source": source_id, "latest": latest_id, "offset": offset, "limit": limit}
    total = await session.scalar(text(f"SELECT count(*) {query}"), params)
    rows = (
        await session.execute(
            text(f"""
        SELECT * {query} ORDER BY created_at DESC, id DESC OFFSET :offset LIMIT :limit
    """),
            params,
        )
    ).mappings()
    return {
        "items": [task_summary(row) for row in rows],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


async def field_contexts(session, source_id, selectors, results, job):
    field_slots = {}
    for selector in selectors:
        slot_id = results.get(selector.uuid, {}).get(
            "businessObjectFieldId", selector.business_object_field_id
        )
        field_slots[selector.uuid] = (
            selector.business_entity_field_id,
            slot_id if recorded_id(slot_id) else None,
        )
    presentations = await field_presentations(session, field_slots.values())
    observations = await observation_values(
        session,
        {
            identity
            for row in results.values()
            for identity in (
                row.get("observationId"),
                row.get("previousObservationId", row.get("baselineObservationId")),
            )
            if recorded_id(identity)
        },
    )
    issues = await extraction_issues(session, [(job, row) for row in results.values()])
    tasks = await linked_tasks(session, source_id, results)
    contexts = []
    for selector in selectors:
        row = results.get(selector.uuid, {})
        contexts.append(
            {
                **presentations[field_slots[selector.uuid]],
                "selectorUuid": selector.uuid,
                "selectorVersionId": row.get("selectorVersionId"),
                "selectorVersionUuid": row.get("selectorVersionUuid"),
                "configured": selector.active_version_id is not None,
                "status": row.get("status"),
                **comparison_values(observations, row, job),
                "extractionIssues": issues.get((job.id, row.get("evaluationId")), [])
                if job
                else [],
                "evaluationId": row.get("evaluationId"),
                "task": tasks.get(row.get("taskId")),
            }
        )
    return contexts


async def source_review(session, source_id, *, check_id, tasks_offset, tasks_limit):
    source = await source_record(session, source_id)
    latest = await check_record(session, source_id)
    completed = (
        latest
        if latest and latest[0].status == "completed"
        else await check_record(session, source_id, completed=True)
    )
    selected = latest
    if check_id is not None and (latest is None or check_id != latest[0].id):
        selected = await check_record(session, source_id, check_id=check_id)
        if selected is None:
            raise MonitoringError(404, "MONITORING_CHECK_NOT_FOUND")
    job, check = selected if selected else (None, None)
    results = await captured_results(session, job, check)
    scope = [Selector.uuid.in_(results)]
    if job is not None:
        scope.append(
            Selector.id.in_(
                select(MonitoringJobSelector.selector_id).where(
                    MonitoringJobSelector.job_id == job.id
                )
            )
        )
    if selected is latest:
        scope.append(Selector.active_version_id.is_not(None))
    selectors = list(
        await session.scalars(
            select(Selector)
            .where(Selector.source_id == source_id, or_(*scope))
            .order_by(Selector.business_entity_field_id, Selector.id)
        )
    )
    fields = await field_contexts(session, source_id, selectors, results, job) if selectors else []
    owners = [(source_id, f["businessObject"]["id"]) for f in fields if f["businessObject"]]
    associated = (await source_contexts(session, [source_id], owners))[source_id]
    by_id = {obj["id"]: obj for obj in associated}
    for field in fields:
        if obj := field["businessObject"]:
            field["businessObject"] = by_id.get(obj["id"], obj)
    check_tasks = []
    check_task_total = 0
    if job:
        scope = f"FROM ({MONITORING_TASKS}) t WHERE source_id=:source AND job_id=:job"
        params = {"source": source_id, "job": job.id, "offset": tasks_offset, "limit": tasks_limit}
        check_task_total = await session.scalar(text(f"SELECT count(*) {scope}"), params)
        task_rows = await session.execute(
            text(f"SELECT * {scope} ORDER BY created_at DESC, id DESC OFFSET :offset LIMIT :limit"),
            params,
        )
        check_tasks = [task_summary(row) for row in task_rows.mappings()]
    return {
        "checkTasks": {
            "items": check_tasks,
            "total": check_task_total,
            "offset": tasks_offset,
            "limit": tasks_limit,
        },
        "associatedObjects": associated,
        "id": source_id,
        "source": source,
        "latestCheck": check_summary(latest),
        "latestCompletedCheck": check_summary(completed),
        "selectedCheck": check_summary(selected),
        "snapshot": await capture_snapshot(session, job),
        "fields": fields,
        "earlierTasks": await older_tasks(
            session, source_id, latest[0].id if latest else None, tasks_offset, tasks_limit
        ),
    }


async def field_review(session, source_id, check_id, selector_uuid):
    selected = await check_record(session, source_id, check_id=check_id)
    if selected is None:
        raise MonitoringError(404, "MONITORING_CHECK_NOT_FOUND")
    job, check = selected
    row = (await captured_results(session, job, check)).get(selector_uuid)
    if row is None:
        raise MonitoringError(404, "MONITORING_FIELD_NOT_FOUND")
    snapshot = await capture_snapshot(session, job)
    run = None
    if snapshot is not None and job.extraction_run_id is not None:
        run = await session.scalar(
            select(ExtractionRun).where(
                ExtractionRun.id == job.extraction_run_id,
                ExtractionRun.source_id == source_id,
                ExtractionRun.source_snapshot_id == snapshot.id,
            )
        )
    selector, evaluation = (
        await recorded_selector(session, job, run, row) if snapshot else (None, None)
    )
    return {
        "selector": selector,
        "evaluation": evaluation,
        "extractionRunId": run.id if run is not None else None,
    }
