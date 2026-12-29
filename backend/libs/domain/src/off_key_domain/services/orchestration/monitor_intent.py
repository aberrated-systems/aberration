"""Durable stop and delete transitions of a monitoring service row.

Callers keep their own filters, fences and lock order; these primitives only
spell each transition once.
"""

from datetime import UTC, datetime
from typing import Any, cast

from off_key_core.db.models import MonitoringService, MonitorStopReason
from off_key_core.db.pipeline_locks import complete_stopped_runs
from off_key_core.schemas.radar import RadarOperationalStatus
from sqlalchemy import CursorResult, Select, Update, and_, delete, update

STOP_DETAILS: dict[MonitorStopReason, str] = {
    "collection_changed": "Collection changed. Restart with fresh calibration.",
    "run_failed": "The pipeline run failed. Fix the cause and start the monitor again.",
    "worker_exited": (
        "The worker stopped and did not restart. "
        "Check the monitor before starting it again."
    ),
}


def meant_to_run():
    """Rows whose monitor should run: no stop or delete has been requested."""
    return and_(
        MonitoringService.desired_state == "running",
        MonitoringService.stop_requested_at.is_(None),
    )


def request_stops(
    service_ids: list[str] | Select[str], reason: MonitorStopReason
) -> Update:
    """Request stops only once, preserving any pending reason and generation."""
    return (
        update(MonitoringService)
        .where(MonitoringService.id.in_(service_ids), meant_to_run())
        .values(
            desired_state="stopped",
            stop_requested_at=datetime.now(UTC),
            stop_reason=reason,
            lifecycle_version=MonitoringService.lifecycle_version + 1,
        )
    )


def next_lifecycle_version(service: MonitoringService) -> int:
    return (getattr(service, "lifecycle_version", None) or 1) + 1


def mark_stopping(service: MonitoringService, now: datetime) -> None:
    """Fence new starts while retaining the claim until the pool confirms exit."""
    if service.stop_requested_at is not None and service.desired_state != "running":
        return
    service.desired_state = "stopped"
    service.stop_requested_at = now
    service.lifecycle_version = next_lifecycle_version(service)


def mark_deleting(service: MonitoringService) -> None:
    """Record delete intent."""
    service.desired_state = "deleted"
    service.lifecycle_version = next_lifecycle_version(service)
    service.stop_requested_at = datetime.now(UTC)
    service.stop_reason = None


async def retire_workload(
    workloads, service_id, workload_id, config_fingerprint
) -> bool:
    """Remove a worker and, for intent-tracked rows, any unknown create outcome.

    Reconciliation keeps its own branch: it builds the manager lazily.
    """
    if config_fingerprint:
        return await workloads.remove_intent(service_id, workload_id)
    return await workloads.remove(workload_id)


async def purge_service_rows(session, service_ids: list[str]) -> int:
    """Close the services' runs and delete their service rows."""
    if not service_ids:
        return 0
    await complete_stopped_runs(session, service_ids)
    result = cast(
        CursorResult[Any],
        await session.execute(
            delete(MonitoringService).where(MonitoringService.id.in_(service_ids))
        ),
    )
    return int(result.rowcount or 0)


async def complete_stop(
    session, service: MonitoringService, detail: str | None = None
) -> None:
    """Publish the confirmed stop and end any open run under the execution locks."""
    if detail is None:
        detail = (
            STOP_DETAILS[service.stop_reason]
            if service.stop_reason
            else "Monitor stopped."
        )
    failure = service.operational_status if service.stop_reason == "run_failed" else {}
    status = RadarOperationalStatus(
        stage="stopped",
        detail=detail,
        error=failure.get("error"),
        pipeline_state=failure.get("pipeline_state"),
        updated_at=datetime.now(UTC),
    )
    service.desired_state = "stopped"
    service.lifecycle_version = next_lifecycle_version(service)
    service.operational_stage = status.stage
    service.operational_updated_at = status.updated_at
    service.operational_status = status.model_dump(mode="json", exclude_none=True)
    service.stop_requested_at = None
    service.stop_reason = None
    await session.flush()
    await complete_stopped_runs(session, [service.id])
