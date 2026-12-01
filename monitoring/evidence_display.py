"""Resolve recorded observations in a batch and keep their source/run provenance."""

from collections import defaultdict
from typing import get_args

from sqlalchemy import and_, or_, select

from extraction.schemas.models import ConcreteValue, ExtractionRun, FieldObservation
from extraction.schemas.selector import Selector, SelectorEvaluation, SelectorVersion
from extraction.schemas.selector_tree import ExtractionError
from monitoring.models import MonitoringJobSelector


async def extraction_issues(session, captures):
    ids = {
        field["evaluationId"]
        for job, field in captures
        if job and type(field.get("evaluationId")) is int
    }
    if not ids:
        return {}
    allowed = get_args(ExtractionError)
    rows = await session.execute(
        select(SelectorEvaluation, Selector.uuid, MonitoringJobSelector.job_id)
        .join(SelectorVersion, SelectorVersion.id == SelectorEvaluation.selector_version_id)
        .join(Selector, Selector.id == SelectorVersion.selector_id)
        .join(
            MonitoringJobSelector,
            and_(
                MonitoringJobSelector.version_id == SelectorVersion.id,
                MonitoringJobSelector.selector_id == Selector.id,
            ),
        )
        .where(
            SelectorEvaluation.id.in_(ids),
            MonitoringJobSelector.job_id.in_({j.id for j, _ in captures if j}),
        )
    )
    by_id = {
        (j, e.id, str(sel), e.extraction_run_id, e.source_snapshot_id): e.result_json
        for e, sel, j in rows
    }
    out = {}
    for job, field in captures:
        if not job:
            continue
        key = (
            job.id,
            field.get("evaluationId"),
            str(field.get("selectorUuid")),
            job.extraction_run_id,
            job.source_snapshot_id,
        )
        result = by_id.get(key) or {}
        codes = {
            loc.get("extractionError")
            for recipe in result.get("recipeResults", [])
            if isinstance(recipe, dict)
            for part in recipe.get("partResults", [])
            if isinstance(part, dict)
            for loc in part.get("locatorResults", [])
            if isinstance(loc, dict) and loc.get("extractionError") in allowed
        }
        out[job.id, field.get("evaluationId")] = sorted(codes)
    return out


async def observation_values(session, ids):
    if not ids:
        return {}
    rows = await session.execute(
        select(
            FieldObservation.id,
            ExtractionRun.source_id,
            ExtractionRun.id,
            ConcreteValue.raw_value,
            ConcreteValue.normalized_value,
        )
        .select_from(FieldObservation)
        .join(ExtractionRun, ExtractionRun.id == FieldObservation.extraction_run_id)
        .join(
            ConcreteValue,
            or_(
                ConcreteValue.id == FieldObservation.concrete_value_id,
                and_(
                    FieldObservation.concrete_value_id.is_(None),
                    ConcreteValue.field_observation_id == FieldObservation.id,
                ),
            ),
        )
        .where(FieldObservation.id.in_(ids))
        .order_by(FieldObservation.id, ConcreteValue.value_index, ConcreteValue.id)
    )
    observations = defaultdict(list)
    for observation, source, run, raw, normalized in rows:
        observations[source, observation].append((run, raw, normalized))
    return observations


def comparison_values(rows, field, job):
    previous = field.get("previousObservationId", field.get("baselineObservationId"))
    current = field.get("observationId")
    baseline = rows.get((job.source_id, previous), ()) if job else ()
    observed = (
        [r for r in rows.get((job.source_id, current), ()) if r[0] == job.extraction_run_id]
        if job
        else []
    )

    def values(records, index):
        values = [r[index] for r in records]
        if not values or all(value is None for value in values):
            return None
        return values[0] if len(values) == 1 else values

    return {
        "previousObservationId": previous,
        "observationId": current,
        "previousEvidence": values(baseline, 1),
        "currentEvidence": values(observed, 1),
        "normalizedEvidence": values(observed, 2),
        "comparison": field.get("comparison"),
    }
