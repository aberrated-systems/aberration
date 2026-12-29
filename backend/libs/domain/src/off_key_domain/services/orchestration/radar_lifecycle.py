"""Recover persisted RADAR creation intent after request/process interruption."""

import asyncio

from off_key_core.config.logs import logger
from off_key_core.db.models import MonitoringService
from off_key_core.schemas.radar import RadarOperationalStatus, RadarStartConfig
from off_key_core.schemas.radar_launch import MonitorLaunch
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .monitor_intent import meant_to_run
from .radar_launch import build_monitor_launch
from .radar_workloads import RadarWorkloadManager, WorkloadEnded
from .workload_identity import has_labels, radar_identity_labels, workload_labels


def _saved_launch(service: MonitoringService) -> MonitorLaunch:
    launch = build_monitor_launch(
        service_id=service.id,
        lifecycle_version=service.lifecycle_version,
        collection_fingerprint=service.collection_fingerprint or "",
        config=RadarStartConfig.model_validate(service.launch_config),
        validate_params=False,
    )
    if launch.fingerprint() != service.config_fingerprint:
        raise RuntimeError(
            "Pending RADAR configuration differs from this runtime; stop and restart it"
        )
    return launch


class RadarLifecycleController:
    def __init__(self, session: AsyncSession, workloads: RadarWorkloadManager):
        self.session = session
        self.workloads = workloads

    async def complete_creation(self, service_id: str) -> MonitoringService:
        """Adopt one generation, keeping unconfirmed starts eligible for admission."""
        service = await self.session.get(
            MonitoringService, service_id, populate_existing=True
        )
        if (
            service is None
            or service.desired_state != "running"
            or service.stop_requested_at is not None
        ):
            await self.session.rollback()
            raise RuntimeError("RADAR monitor no longer requests a running workload")
        if service.workload_id:
            workload_id = service.workload_id
            failed = service.operational_stage == "failed"
            await self.session.commit()
            await self.workloads.check_started(workload_id)
            if failed:
                raise RuntimeError("RADAR monitor failed; stop and restart it")
            return service
        failed = service.operational_stage == "failed"
        try:
            launch = _saved_launch(service)
        except (ValueError, RuntimeError) as error:
            await self._report_launch_problem(
                service_id,
                service.lifecycle_version,
                RadarOperationalStatus(
                    stage="failed",
                    detail="Invalid configuration. Stop and restart this monitor.",
                    error=type(error).__name__,
                ),
            )
            raise
        await self.session.commit()

        try:
            if failed:
                workload = await self.workloads.find(service_id)
                if workload is None:
                    raise RuntimeError("RADAR monitor failed; stop and restart it")
                if not has_labels(workload, radar_identity_labels(launch)):
                    raise RuntimeError(
                        "Existing RADAR workload does not match its persisted intent"
                    )
                await self.workloads.check_started(workload.id)
            else:
                workload = await self.workloads.ensure(launch)
                await self.workloads.validate_started(workload)
        except WorkloadEnded as error:
            await self._attach(launch, error.workload_id, ended=True)
            raise
        except Exception as error:
            await self._report_launch_problem(
                service_id,
                launch.lifecycle_version,
                RadarOperationalStatus(
                    stage="starting",
                    detail="Could not confirm startup. Retrying automatically.",
                    error=type(error).__name__,
                    is_stale=True,
                ),
            )
            raise
        return await self._attach(launch, workload.id)

    async def _report_launch_problem(
        self, service_id: str, version: int, status: RadarOperationalStatus
    ) -> None:
        """A launch error is neither a heartbeat nor a replacement for one."""
        await self.session.execute(
            update(MonitoringService)
            .where(
                MonitoringService.id == service_id,
                MonitoringService.lifecycle_version == version,
                meant_to_run(),
                MonitoringService.workload_id.is_(None),
                MonitoringService.operational_updated_at.is_(None),
                MonitoringService.operational_stage != "failed",
            )
            .values(
                operational_stage=status.stage,
                operational_status=status.model_dump(mode="json", exclude_none=True),
            )
        )
        await self.session.commit()

    async def _attach(
        self, launch: MonitorLaunch, workload_id: str, *, ended: bool = False
    ) -> MonitoringService:
        """Attach even a known exit so reconciliation can finish its stop."""
        service = await self.session.get(
            MonitoringService,
            launch.service_id,
            with_for_update=True,
            populate_existing=True,
        )
        if (
            service is None
            or service.lifecycle_version != launch.lifecycle_version
            or service.desired_state != "running"
            or service.stop_requested_at is not None
            or service.workload_id not in (None, workload_id)
        ):
            await self.session.rollback()
            await self.workloads.remove(workload_id)
            raise RuntimeError("RADAR monitor changed while its workload was starting")

        if service.workload_id is None:
            service.workload_id = workload_id
            if (
                service.operational_updated_at is None
                and service.operational_stage == "starting"
                and (ended or (service.operational_status or {}).get("error"))
            ):
                status = (
                    RadarOperationalStatus(
                        stage="failed", detail="The worker exited during startup."
                    )
                    if ended
                    else RadarOperationalStatus()
                )
                service.operational_stage = status.stage
                service.operational_status = status.model_dump(
                    mode="json", exclude_none=True
                )
        failed = not ended and service.operational_stage == "failed"
        await self.session.commit()
        if failed:
            raise RuntimeError("RADAR monitor failed; stop and restart it")
        return service

    async def recover_pending(self) -> None:
        """Finish durable requests without involving an expired HTTP request."""
        ids = list(
            (
                await self.session.scalars(
                    select(MonitoringService.id).where(
                        meant_to_run(),
                        MonitoringService.workload_id.is_(None),
                        MonitoringService.config_fingerprint.is_not(None),
                    )
                )
            ).all()
        )
        await self.session.commit()
        for service_id in ids:
            try:
                await self.complete_creation(service_id)
            except Exception:
                await self.session.rollback()
                logger.exception(
                    "RADAR pending creation requires retry service_id=%s", service_id
                )

    async def remove_orphans(self) -> None:
        """Retire delayed remote creations whose durable intent was deleted."""
        workloads = await self.workloads.list_managed()
        candidates = {
            workload.id: service_id
            for workload in workloads
            if workload.id
            and (service_id := workload_labels(workload).get("radar_service_id"))
        }
        if not candidates:
            return
        running = set(
            await self.session.scalars(
                select(MonitoringService.id).where(
                    MonitoringService.id.in_(set(candidates.values())),
                    MonitoringService.desired_state == "running",
                )
            )
        )
        await self.session.commit()
        # Durable intents never transition back to running under the same ID.
        orphans = [
            workload_id
            for workload_id, service_id in candidates.items()
            if service_id not in running
        ]
        await asyncio.gather(
            *(self._retire_orphan(workload_id) for workload_id in orphans)
        )

    async def _retire_orphan(self, workload_id: str) -> None:
        try:
            await self.workloads.remove(workload_id)
        except Exception:
            logger.exception(
                "RADAR orphan cleanup deferred workload_id=%s", workload_id
            )
