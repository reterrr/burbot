"""Safe, recorded facts about execution. No worker messages, headers or request bodies."""

from monitoring.archives import summarize_archive

# Only stages identified by the worker/server contract can be named.
FAILURES = {
    "NAVIGATION_FAILED": (
        "Navigation",
        "The browser reported that navigation failed.",
        "Open the source to check its current availability.",
    ),
    "PAGE_TIMEOUT": (
        "Navigation",
        "The page did not finish loading within the allowed time.",
        "Open the source and compare the previous check.",
    ),
    "HTTP_ERROR": (
        "HTTP response",
        "The worker reported an unsuccessful HTTP response.",
        "Check whether the source is accessible.",
    ),
    "UNSUPPORTED_CONTENT_TYPE": (
        "Content type",
        "The response format is unsupported by this worker.",
        "Check the document or page returned by the source.",
    ),
    "CAPTURE_FAILED": (
        "Snapshot capture",
        "The worker could not capture the page.",
        "Compare the source with the last available snapshot.",
    ),
    "UPLOAD_FAILED": (
        "Artifact upload",
        "The worker could not upload the capture.",
        "Review the previous check and the available archive.",
    ),
    "CANCELLED": (None, "The monitoring attempt was cancelled.", "Review the check history."),
    "LEASE_EXPIRED": (
        None,
        "The worker's execution lease expired.",
        "Review the attempt history and worker availability.",
    ),
    "PROCESSING_FAILED": (
        "Processing",
        "Processing failed. The specific operation was not recorded.",
        "Inspect the recorded snapshot and previous check.",
    ),
}
UNKNOWN = (
    "The check failed, but the backend did not record sufficient diagnostics "
    "to identify the failed step."
)


def safe_error_code(code):
    return code if code in FAILURES else None


def check_display(
    *, status, code, claimed, acquired, attempts, processing, results, policy, archive
):
    evaluations = None
    if isinstance(results, list):
        evaluated = sum(
            1
            for r in results
            if isinstance(r, dict) and (r.get("selectorUuid") or r.get("evaluationId"))
        )
        if evaluated or status == "completed":
            evaluations = evaluated
    if (
        evaluations is None
        and status == "failed"
        and code in ("NAVIGATION_FAILED", "PAGE_TIMEOUT", "HTTP_ERROR", "UNSUPPORTED_CONTENT_TYPE")
        and acquired is None
    ):
        evaluations = 0
    failure = None
    if status == "failed":
        step, explanation, action = FAILURES.get(
            code, (None, UNKNOWN, "Review the source and the previous check.")
        )
        failure = {
            "category": "Monitoring failure",
            "step": step,
            "code": code if code in FAILURES else None,
            "explanation": explanation,
            "exactCauseAvailable": step is not None and code != "PROCESSING_FAILED",
            "lastSuccessfulStep": "Acquisition recorded"
            if acquired
            else "Worker claimed the job"
            if claimed
            else None,
            "attempts": attempts,
            "processingAttempts": processing,
            "action": action,
        }
    return {
        "fieldEvaluationCount": evaluations,
        "failure": failure,
        "archive": summarize_archive(policy, archive),
    }


def job_display(job, check):
    return check_display(
        status=job.status,
        code=job.error_code,
        claimed=job.claimed_at,
        acquired=check.acquired_at if check else None,
        attempts=job.attempt_count,
        processing=job.processing_attempts,
        results=check.field_results if check else None,
        policy=job.snapshot_policy,
        archive=job.archive_result,
    )
