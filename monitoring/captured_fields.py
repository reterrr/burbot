"""Identify the pinned field of each recorded result, including legacy evaluation-only rows."""

from uuid import UUID

from sqlalchemy import and_, select

from extraction.schemas.selector import Selector, SelectorEvaluation, SelectorVersion
from monitoring.models import MonitoringJobSelector
from monitoring.presentation import recorded_id
from monitoring.review import EVIDENCE_STATUS


async def captured_fields(session, pairs):
    jobs = {job.id: (job, (check.field_results or []) if check else []) for job, check in pairs}
    legacy = {
        row["evaluationId"]
        for _, rows in jobs.values()
        for row in rows
        if not row.get("selectorUuid") and recorded_id(row.get("evaluationId"))
    }
    recovered = {}
    if legacy:
        records = await session.execute(
            select(MonitoringJobSelector.job_id, SelectorEvaluation, Selector)
            .select_from(SelectorEvaluation)
            .join(SelectorVersion, SelectorVersion.id == SelectorEvaluation.selector_version_id)
            .join(Selector, Selector.id == SelectorVersion.selector_id)
            .join(
                MonitoringJobSelector,
                and_(
                    MonitoringJobSelector.version_id == SelectorVersion.id,
                    MonitoringJobSelector.selector_id == Selector.id,
                ),
            )
            .where(SelectorEvaluation.id.in_(legacy), MonitoringJobSelector.job_id.in_(jobs))
        )
        for job_id, evaluation, selector in records:
            job = jobs[job_id][0]
            if (
                job.source_id == selector.source_id
                and job.extraction_run_id == evaluation.extraction_run_id
                and job.source_snapshot_id == evaluation.source_snapshot_id
            ):
                recovered[job_id, evaluation.id] = selector.uuid
    result = {}
    for job_id, (_, rows) in jobs.items():
        fields = {}
        for row in rows:
            if row.get("status") not in EVIDENCE_STATUS:
                continue
            identity = row.get("selectorUuid") or recovered.get((job_id, row.get("evaluationId")))
            try:
                identity = UUID(str(identity))
            except ValueError:
                continue
            fields[identity] = {**row, "selectorUuid": str(identity)}
        result[job_id] = fields
    return result
