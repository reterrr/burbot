"""Operation privileges issued by the monitoring operator."""

from enum import StrEnum


class AgentCapability(StrEnum):
    MONITORING_JOBS = "monitoring.jobs"
    SNAPSHOT_OPEN = "snapshot.open"
