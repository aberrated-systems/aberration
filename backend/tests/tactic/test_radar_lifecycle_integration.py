"""Durable RADAR intent and real pool adoption after controller interruption."""

import asyncio
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from off_key_core.db.collection import lock_collection_configuration
from off_key_core.db.migrate import apply_migrations
from off_key_core.db.models import (
    Agent,
    MonitorEventRecord,
    MonitoringService,
    PipelineRun,
    PipelineRunEvent,
    RadarRuntimeCheckpoint,
)
from off_key_core.db.workloads import RadarWorkload
from off_key_core.schemas.collection_policy import CollectionPolicy
from off_key_core.schemas.radar import RadarStartConfig
from off_key_core.schemas.system import SystemChange
from off_key_core.schemas.system_collection import SystemCollectionChange
from off_key_domain.config.system_live import SystemLiveSettings
from off_key_domain.errors import ConflictError, ForbiddenError
from off_key_domain.services.catalogue import system_collection
from off_key_domain.services.catalogue.system import SystemService
from off_key_domain.services.orchestration import (
    collection_monitors,
    radar_workloads,
)
from off_key_domain.services.orchestration import radar as radar_module
from off_key_domain.services.orchestration.radar_launch import (
    build_monitor_launch,
    build_radar_workload_labels,
)
from off_key_domain.services.orchestration.radar_lifecycle import (
    RadarLifecycleController,
)
from off_key_domain.services.orchestration.radar_queries import (
    RadarServiceQueries,
)
from off_key_domain.services.orchestration.radar_workloads import (
    MONITOR_MODULE,
    RadarWorkloadManager,
)
from off_key_domain.services.orchestration.reconciliation import (
    RadarStatusReconciliationService,
)
from off_key_domain.services.orchestration.workload_identity import (
    radar_workload_name,
)
from off_key_radar.admission import (
    require_monitor_admission,
)
from off_key_radar.config.config import RadarConfig
from off_key_radar.database import DatabaseWriter
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.support.env import DATABASE_ENVIRONMENT, set_environment
from tests.support.form_pipeline import form_launch, stored_revision, stored_run
from tests.support.radar_pool import RUNTIME, running_pool

# A runtime no replica runs: its workloads wait for room, as on a full pool.
ELSEWHERE = "registry/radar:elsewhere"
# A child that takes two seconds to end after SIGTERM, like RADAR flushing.
SLOW_STOP = "slow-stop"
# Each child runs the code of its row's module, so one pool serves every scenario.
CHILD = {
    MONITOR_MODULE: "import time; time.sleep(120)",
    SLOW_STOP: """
import signal, sys, time
signal.signal(signal.SIGTERM, lambda *_: (time.sleep(2), sys.exit(0)))
time.sleep(120)
""",
}


@pytest.fixture(autouse=True)
def database_environment(monkeypatch):
    set_environment(monkeypatch, DATABASE_ENVIRONMENT)
    monkeypatch.setenv("TACTIC_RADAR_IMAGE", RUNTIME)
    monkeypatch.setenv("TACTIC_RADAR_STARTUP_GRACE_SECONDS", "0.2")


@pytest_asyncio.fixture
async def lifecycle_engine(disposable_database):
    with disposable_database.begin() as connection:
        apply_migrations(connection)
    engine = create_async_engine(
        disposable_database.url.set(drivername="postgresql+asyncpg")
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
def lifecycle_database(lifecycle_engine):
    return async_sessionmaker(lifecycle_engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def pool_workloads(lifecycle_engine, lifecycle_database, monkeypatch):
    """A real pool replica, and every RadarWorkloadManager reading its table."""
    monkeypatch.setattr(
        radar_workloads, "get_async_session_local", lambda: lifecycle_database
    )
    async with running_pool(
        lifecycle_engine, code=CHILD, max_restarts=1, stop_timeout_seconds=10
    ) as pool:
        yield RadarWorkloadManager(), pool


async def pending_monitor(sessions, workloads, *, code=None, runtime=RUNTIME):
    service_id = str(uuid4())
    config = form_launch(
        service_name="review-" + service_id, topics=["telemetry/entity/value"]
    )
    launch = build_monitor_launch(
        service_id=service_id,
        lifecycle_version=1,
        collection_fingerprint="review-collection",
        config=config,
        validate_params=False,
    )
    async with sessions.begin() as session:
        session.add(
            MonitoringService(
                id=service_id,
                service_name=config.service_name,
                topics=config.topics,
                desired_state="running",
                lifecycle_version=1,
                launch_config=config.model_dump(mode="json"),
                config_fingerprint=launch.fingerprint(),
                collection_fingerprint="review-collection",
                operational_stage="starting",
            )
        )
    # A create can finish even though the requesting controller dies before
    # binding its id: the row exists and the pool runs it.
    workload = await workloads.submit(
        name=radar_workload_name(service_id),
        module=code or MONITOR_MODULE,
        runtime=runtime,
        launch=launch,
        labels=build_radar_workload_labels(launch, runtime),
        restart=True,
    )
    return service_id, workload


def launch_for_reading(service_name, topic, reading_id):
    """A stored launch whose only binding claims this catalogue reading."""
    launch = form_launch(service_name=service_name, topics=[topic])
    launch.component_graph.bindings[0].reading_id = reading_id
    return launch.model_dump(mode="json")


async def wait_for_workload_state(workloads, workload, expected):
    state = None
    try:
        async with asyncio.timeout(30):
            while True:
                state, _ = await workloads.get_status_and_labels(workload.id)
                if state == expected:
                    return
                await asyncio.sleep(0.05)
    except TimeoutError:
        pytest.fail(
            f"RADAR workload {workload.id}: expected {expected!r}, last {state!r}",
            pytrace=False,
        )


async def running_monitor(sessions, workloads, *, code=None):
    service_id, workload = await pending_monitor(sessions, workloads, code=code)
    async with sessions() as session:
        await RadarLifecycleController(session, workloads).complete_creation(service_id)
    await wait_for_workload_state(workloads, workload, "running")
    return service_id, workload


async def kill_child(pool, workload):
    """End a running child the way the kernel's OOM killer would."""
    pool.children[workload.id].process.kill()


async def set_runtime(sessions, workload, runtime):
    async with sessions.begin() as session:
        await session.execute(
            update(RadarWorkload)
            .where(RadarWorkload.id == workload.id)
            .values(runtime=runtime)
        )


FAILED_TASK = {"stage": "failed", "detail": "Previous task failed"}


async def record_operational_status(sessions, service_id, stage, payload, **values):
    """Persist a runtime heartbeat the way RADAR does and return its timestamp."""
    heartbeat = datetime.now(UTC)
    async with sessions.begin() as session:
        await session.execute(
            update(MonitoringService)
            .where(MonitoringService.id == service_id)
            .values(
                operational_stage=stage,
                operational_status=payload,
                operational_updated_at=heartbeat,
                **values,
            )
        )
    return heartbeat


@asynccontextmanager
async def paused_reconciliation(reconciler, sessions, monkeypatch):
    """Hold a real workload observation until the concurrent write commits."""
    entered, release = asyncio.Event(), asyncio.Event()
    observations = {}
    probe = reconciler.workloads.statuses_and_labels

    async def delayed_probe(workload_ids):
        found = await probe(workload_ids)
        observations.update(
            (workload_id, state)
            for workload_id, (state, _) in zip(workload_ids, found, strict=True)
            if workload_id
        )
        entered.set()
        await release.wait()
        return found

    with monkeypatch.context() as patch:
        patch.setattr(reconciler.workloads, "statuses_and_labels", delayed_probe)
        async with sessions() as session:
            task = asyncio.create_task(reconciler._reconcile_with_session(session))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                yield observations
            finally:
                release.set()
                await asyncio.wait_for(task, 10)


@pytest.mark.asyncio
async def test_cancelled_creation_is_adopted_once_and_keeps_sensor_claim(
    lifecycle_database, pool_workloads
):
    sessions = lifecycle_database
    workloads, _ = pool_workloads
    service_id, workload = await pending_monitor(sessions, workloads)
    entered_validation = asyncio.Event()
    original_validation = workloads.validate_started

    async def await_interruption(remote):
        assert remote.id == workload.id
        entered_validation.set()
        await asyncio.Event().wait()

    # Interrupt after the real row was read, replacing no storage, lookup,
    # identity or worker ownership operation.
    workloads.validate_started = await_interruption
    async with sessions() as session:
        creation = asyncio.create_task(
            RadarLifecycleController(session, workloads).complete_creation(service_id)
        )
        await asyncio.wait_for(entered_validation.wait(), 10)
        creation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await creation
    workloads.validate_started = original_validation
    async with sessions() as session:
        pending = await session.get(MonitoringService, service_id)
        assert pending.workload_id is None and pending.active
        orchestration = radar_module.RadarOrchestrationService(session)
        with pytest.raises(ValueError, match="already watched by active service"):
            await orchestration._assert_topics_available(
                topics=["telemetry/entity/value"],
                service_name="another",
                reading_ids=["telemetry/entity/value"],
            )
        await session.rollback()

    async def recover():
        async with sessions() as session:
            return await RadarLifecycleController(session, workloads).complete_creation(
                service_id
            )

    first, second = await asyncio.gather(recover(), recover())
    assert first.workload_id == second.workload_id == workload.id
    async with sessions() as session:
        assert (
            await session.scalar(
                select(func.count()).where(
                    RadarWorkload.name == radar_workload_name(service_id)
                )
            )
            == 1
        )


@pytest.mark.asyncio
async def test_recovered_shadow_monitor_keeps_its_original_starter(
    lifecycle_database, monkeypatch
):
    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    owner = Agent(id=7, name="Designer", key_hash="h", starts="shadow")
    other = Agent(id=8, name="Other", key_hash="other", starts="shadow")
    config = form_launch(service_name="recover-shadow", shadow=True)
    monkeypatch.setattr(
        radar_module.RadarOrchestrationService,
        "_collection_fingerprint",
        AsyncMock(return_value="review-collection"),
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            workloads, "validate_started", AsyncMock(side_effect=TimeoutError)
        )
        async with sessions() as session:
            orchestration = radar_module.RadarOrchestrationService(
                session, workloads=workloads
            )
            with pytest.raises(TimeoutError):
                await orchestration.create_radar_service(config, caller=owner)

    async with sessions() as session:
        service = (await session.scalars(select(MonitoringService))).one()
        assert service.workload_id is None
        record = (await session.scalars(select(MonitorEventRecord))).one()
        assert record.service_id == service.id
        assert record.event == "started" and record.shadow
        assert record.author_kind == "agent" and record.agent_id == owner.id
        assert record.author == owner.name
        await RadarLifecycleController(session, workloads).recover_pending()
        await session.refresh(service)
        assert service.workload_id is not None
        orchestration = radar_module.RadarOrchestrationService(
            session, workloads=workloads
        )
        retry = await orchestration.create_radar_service(config, caller=other)
        assert retry.id == service.id
        assert (
            await session.scalar(select(func.count()).select_from(MonitorEventRecord))
            == 1
        )
        with pytest.raises(ForbiddenError):
            await orchestration.stop_monitor_as(service.id, other, "Stop")
        assert await orchestration.stop_monitor_as(service.id, owner, "Test complete")


@pytest.mark.asyncio
async def test_uncertain_launch_keeps_the_worker_admissible_until_recovered(
    lifecycle_database, monkeypatch
):
    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    service_id, workload = await pending_monitor(sessions, workloads)

    async def lost_reply(_workload):
        raise TimeoutError("Lost the pool's reply")

    async with sessions() as session:
        controller = RadarLifecycleController(session, workloads)
        with monkeypatch.context() as patch:
            patch.setattr(workloads, "validate_started", lost_reply)
            with pytest.raises(TimeoutError):
                await controller.complete_creation(service_id)

    # The pool can claim its row before the next reconciliation pass.
    await require_monitor_admission(service_id, 1, session_factory=sessions)
    async with sessions() as session:
        pending = await session.get(MonitoringService, service_id)
        assert pending.active and pending.workload_id is None
        assert pending.operational_updated_at is None
        assert pending.operational_status["error"] == "TimeoutError"
        detail = await RadarServiceQueries(session, workloads).get(service_id)
        assert detail["operational_status"]["stage"] == "starting"
        await RadarLifecycleController(session, workloads).recover_pending()

    async with sessions() as session:
        recovered = await session.get(MonitoringService, service_id)
        assert recovered.workload_id == workload.id
        assert recovered.operational_stage == "starting"
        assert not recovered.operational_status.get("error")
        assert recovered.operational_updated_at is None
    await require_monitor_admission(service_id, 1, session_factory=sessions)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "version"), [("operational", 1), ("failed", 1), ("starting", 2)]
)
async def test_late_launch_error_cannot_replace_a_newer_report_or_generation(
    lifecycle_database, monkeypatch, stage, version
):
    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    service_id, _ = await pending_monitor(sessions, workloads)
    report = {"stage": stage, "detail": "Newer status"}

    async def lose_reply_after_change(_workload):
        async with sessions.begin() as session:
            row = await session.get(MonitoringService, service_id)
            row.lifecycle_version = version
            row.operational_stage = stage
            row.operational_status = report
            if version == 1:
                row.operational_updated_at = datetime.now(UTC)
        raise TimeoutError

    monkeypatch.setattr(workloads, "validate_started", lose_reply_after_change)
    async with sessions() as session:
        with pytest.raises(TimeoutError):
            await RadarLifecycleController(session, workloads).complete_creation(
                service_id
            )
    async with sessions() as session:
        service = await session.get(MonitoringService, service_id)
        assert service.operational_status == report
        assert service.operational_stage == stage
    if stage == "failed" or version != 1:
        with pytest.raises(RuntimeError, match="no longer owns"):
            await require_monitor_admission(service_id, 1, session_factory=sessions)


@pytest.mark.asyncio
async def test_a_worker_that_ended_during_startup_reaches_reconciliation(
    lifecycle_database,
):
    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    service_id, workload = await pending_monitor(sessions, workloads)
    async with sessions.begin() as session:
        row = await session.get(RadarWorkload, workload.id)
        row.state = "failed"
        row.detail = "Startup failed"

    async with sessions() as session:
        with pytest.raises(RuntimeError, match="Startup failed"):
            await RadarLifecycleController(session, workloads).complete_creation(
                service_id
            )
        service = await session.get(MonitoringService, service_id)
        assert service.workload_id == workload.id
        assert service.active
        assert service.operational_stage == "failed"
        reconciler = RadarStatusReconciliationService(workloads=workloads)
        await reconciler._reconcile_with_session(session)
        await session.refresh(service)
        assert service.stop_requested_at is not None
        assert service.active
        await reconciler._reconcile_with_session(session)
        await session.refresh(service)
        assert not service.active
        assert await workloads.find(service_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("ended_before_heartbeat", "Startup failed"),
        ("ended_after_heartbeat", "Startup failed"),
        ("fatal_before_attach", "RADAR monitor failed"),
    ],
)
async def test_retrying_creation_after_early_exit_or_fatal_failure_still_fails(
    lifecycle_database, scenario, expected
):
    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    service_id, workload = await pending_monitor(sessions, workloads)
    if scenario == "ended_after_heartbeat":
        await record_operational_status(
            sessions, service_id, "starting", {"stage": "starting"}
        )
    if scenario == "fatal_before_attach":
        await record_operational_status(
            sessions,
            service_id,
            "failed",
            {"stage": "failed", "detail": "Fatal worker failure"},
        )
    else:
        async with sessions.begin() as session:
            row = await session.get(RadarWorkload, workload.id)
            row.state = "failed"
            row.detail = "Startup failed"

    async with sessions() as session:
        controller = RadarLifecycleController(session, workloads)
        with pytest.raises(RuntimeError, match=expected):
            await controller.complete_creation(service_id)
        service = await session.get(
            MonitoringService, service_id, populate_existing=True
        )
        assert service.workload_id == workload.id
        if scenario == "fatal_before_attach":
            assert service.operational_status["detail"] == "Fatal worker failure"
        with pytest.raises(RuntimeError, match=expected):
            await controller.complete_creation(service_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [False, True])
async def test_stale_completion_removes_only_its_own_workload_id(
    lifecycle_database, monkeypatch, ended
):
    from off_key_domain.services.orchestration.radar_workloads import WorkloadEnded

    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    service_id, workload_v1 = await pending_monitor(sessions, workloads)
    replacement = {}

    async def replace_during_validation(current):
        assert current.id == workload_v1.id
        await workloads.remove(workload_v1.id)
        async with sessions.begin() as session:
            service = await session.get(MonitoringService, service_id)
            service.lifecycle_version = 2
            launch_v2 = build_monitor_launch(
                service_id=service_id,
                lifecycle_version=2,
                collection_fingerprint=service.collection_fingerprint or "",
                config=form_launch(
                    service_name=service.service_name, topics=service.topics
                ),
                validate_params=False,
            )
            service.config_fingerprint = launch_v2.fingerprint()
        workload_v2 = await workloads.submit(
            name=radar_workload_name(service_id),
            module=MONITOR_MODULE,
            runtime=RUNTIME,
            launch=launch_v2,
            labels=build_radar_workload_labels(launch_v2, RUNTIME),
            restart=True,
        )
        replacement["id"] = workload_v2.id
        if ended:
            raise WorkloadEnded(current)

    monkeypatch.setattr(workloads, "validate_started", replace_during_validation)
    async with sessions() as session:
        with pytest.raises(
            RuntimeError, match="changed while its workload was starting"
        ):
            await RadarLifecycleController(session, workloads).complete_creation(
                service_id
            )

    surviving = await workloads.find(service_id)
    assert surviving is not None
    assert surviving.id == replacement["id"]


@pytest.mark.asyncio
async def test_deleted_intent_fences_late_worker_and_orphan_cleanup(
    lifecycle_database, pool_workloads
):
    sessions = lifecycle_database
    workloads, _ = pool_workloads
    service_id, workload = await pending_monitor(sessions, workloads)
    other_id, other_workload = await pending_monitor(sessions, workloads)
    async with sessions.begin() as session:
        for monitor_id, row in ((service_id, workload), (other_id, other_workload)):
            monitor = await session.get(MonitoringService, monitor_id)
            monitor.workload_id = row.id
    async with sessions() as session:
        overview = await RadarServiceQueries(session, workloads).list(
            include_workload_status=True
        )
        assert {item["id"] for item in overview} == {service_id, other_id}
        assert all(item["model_type"] == "component_graph" for item in overview)
        await require_monitor_admission(service_id, 1, session_factory=sessions)
    async with sessions.begin() as session:
        await session.execute(
            update(MonitoringService)
            .where(MonitoringService.id == service_id)
            .values(desired_state="deleted", lifecycle_version=2)
        )
    with pytest.raises(RuntimeError, match="no longer owns"):
        await require_monitor_admission(service_id, 1, session_factory=sessions)
    async with sessions.begin() as session:
        await session.execute(
            delete(MonitoringService).where(MonitoringService.id == service_id)
        )
    with pytest.raises(RuntimeError, match="no longer owns"):
        await require_monitor_admission(service_id, 1, session_factory=sessions)
    async with sessions() as session:
        await RadarLifecycleController(session, workloads).remove_orphans()
    assert await workloads.find(service_id) is None
    # A monitor that still runs keeps its workload.
    assert (await workloads.find(other_id)).id == other_workload.id


@pytest.mark.asyncio
async def test_admission_rejects_stale_generation_and_collection_stop(
    lifecycle_database,
):
    sessions = lifecycle_database
    async with sessions.begin() as session:
        session.add(
            MonitoringService(
                id="generation",
                service_name="generation",
                topics=[],
                lifecycle_version=2,
                desired_state="running",
            )
        )
    with pytest.raises(RuntimeError, match="no longer owns"):
        await require_monitor_admission(
            "generation",
            1,
            session_factory=sessions,
        )
    await require_monitor_admission(
        "generation",
        2,
        session_factory=sessions,
    )
    async with sessions.begin() as session:
        await session.execute(
            update(MonitoringService)
            .where(MonitoringService.id == "generation")
            .values(desired_state="stopped")
        )
    with pytest.raises(RuntimeError, match="no longer owns"):
        await require_monitor_admission(
            "generation",
            2,
            session_factory=sessions,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("linked_run", [False, True])
async def test_component_failure_survives_cleanup(lifecycle_database, linked_run):
    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    service_id, workload = await pending_monitor(sessions, workloads)
    async with sessions.begin() as session:
        service = await session.get(MonitoringService, service_id)
        service.workload_id = workload.id
        launch = RadarStartConfig.model_validate(service.launch_config)
        if linked_run:
            session.add_all(stored_revision(launch))
            await session.flush()
            session.add(stored_run(launch, service_id))
        row = await session.get(RadarWorkload, workload.id)
        row.state = "failed"
        session.add(
            RadarRuntimeCheckpoint(
                service_id=service_id,
                format_version=1,
                configuration_fingerprint=service.config_fingerprint,
                runtime_fingerprint=RUNTIME,
                processed_count=1,
                saved_at=datetime.now(UTC),
                payload=b"saved",
                signature="owner",
            )
        )
    config = RadarConfig(service_id=service_id, component_graph=launch.component_graph)
    writer = DatabaseWriter(config, sessions, managed_checkpoints=True)
    await writer.load_checkpoint(service_id)
    await writer.fail_pipeline_run(
        "Wasm component trapped", diagnostics={"node": "rule"}
    )
    await writer.fail_pipeline_run("Repeated failure")

    async with sessions() as session:
        pending = await session.get(MonitoringService, service_id)
        assert pending.active and pending.stop_reason == "run_failed"
        assert pending.lifecycle_version == 2
        assert not await writer._update_service_operational_status(
            session, {"stage": "stopped"}
        )
        detail = await RadarServiceQueries(session, workloads).get(service_id)
        assert detail["operational_status"]["error"] == "Wasm component trapped"

    async with sessions() as session:
        await RadarStatusReconciliationService(
            workloads=workloads
        )._reconcile_with_session(session)
    async with sessions() as session:
        assert await session.get(RadarWorkload, workload.id) is None
        queries = RadarServiceQueries(session, workloads)
        (summary,) = await queries.list()
        detail = await queries.get(service_id)
        for result in (summary, detail):
            assert not result["status"]
            status = result["operational_status"]
            assert status["stage"] == "stopped"
            assert "run failed" in status["detail"]
            assert status["error"] == "Wasm component trapped"
        assert detail["operational_status"]["pipeline_state"] == {"node": "rule"}
        if linked_run:
            run = await session.get(PipelineRun, f"run-{service_id}")
            assert run.status == "failed" and run.ended_at is not None
            assert run.error == "Wasm component trapped"
            assert run.final_status["stage"] == "failed"
            assert (await session.scalars(select(PipelineRunEvent.kind))).all() == [
                "run_failed"
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stop_radar_service", "delete_radar_service"])
async def test_manual_removal_refreshes_a_concurrent_worker_stop(
    lifecycle_database, operation
):
    sessions = lifecycle_database
    workloads = RadarWorkloadManager(sessions)
    async with sessions.begin() as session:
        session.add(
            MonitoringService(
                id="exited",
                service_name="exited",
                topics=[],
                config_fingerprint="managed",
                workload_id="gone",
                operational_stage="failed",
            )
        )
    async with sessions() as member:
        cached = await member.get(MonitoringService, "exited")
        async with sessions() as control:
            await RadarStatusReconciliationService(
                workloads=workloads
            )._reconcile_with_session(control)
            pending = await control.get(MonitoringService, "exited")
            assert pending.stop_reason == "worker_exited"
        assert cached.stop_reason is None
        api = radar_module.RadarOrchestrationService(member, workloads=workloads)
        assert await getattr(api, operation)("exited")
        assert cached.lifecycle_version == pending.lifecycle_version + 1
    async with sessions() as session:
        assert await session.get(MonitoringService, "exited") is None


@pytest.mark.asyncio
async def test_pending_configuration_failure_is_visible_without_releasing_claim(
    lifecycle_database,
):
    sessions = lifecycle_database
    config = form_launch(service_name="failed", topics=["telemetry/entity/value"])
    async with sessions.begin() as session:
        session.add(
            MonitoringService(
                id="failed",
                service_name="failed",
                topics=config.topics,
                desired_state="running",
                lifecycle_version=1,
                launch_config=config.model_dump(mode="json"),
                config_fingerprint="obsolete",
            )
        )
    async with sessions() as session:
        with pytest.raises(RuntimeError, match="differs from this runtime"):
            await RadarLifecycleController(session, None).complete_creation("failed")
        monitor = await session.get(MonitoringService, "failed", populate_existing=True)
        assert monitor.active and monitor.desired_state == "running"
        assert monitor.workload_id is None
        assert monitor.operational_stage == "failed"
        assert monitor.operational_status["error"] == "RuntimeError"


@pytest.mark.asyncio
@pytest.mark.parametrize("workload_state", ["pending", "running", "failed"])
async def test_reconciliation_latency_does_not_block_or_overwrite_heartbeat(
    lifecycle_database,
    pool_workloads,
    monkeypatch,
    workload_state,
):
    sessions = lifecycle_database
    workloads, pool = pool_workloads
    service_id, workload = await pending_monitor(
        sessions,
        workloads,
        runtime=ELSEWHERE if workload_state == "pending" else RUNTIME,
    )
    async with sessions() as session:
        await RadarLifecycleController(session, workloads).complete_creation(service_id)
    if workload_state == "failed":
        await wait_for_workload_state(workloads, workload, "running")
        await kill_child(pool, workload)
    await wait_for_workload_state(workloads, workload, workload_state)
    reconciler = RadarStatusReconciliationService(workloads=workloads)
    payload = {
        "stage": "operational",
        "processed_message_count": 123,
        "is_stale": False,
    }
    async with paused_reconciliation(reconciler, sessions, monkeypatch) as observations:
        assert observations == {workload.id: workload_state}
        async with asyncio.timeout(2):
            heartbeat = await record_operational_status(
                sessions, service_id, "operational", payload
            )
    async with sessions() as session:
        current = await session.get(MonitoringService, service_id)
        assert current.active, observations
        assert current.operational_stage == "operational"
        assert current.operational_status == payload
        assert current.operational_updated_at == heartbeat


@pytest.mark.asyncio
async def test_delete_holds_claim_until_the_child_stops_without_database_lock(
    lifecycle_database, pool_workloads
):
    sessions = lifecycle_database
    workloads, pool = pool_workloads
    service_id, workload = await running_monitor(sessions, workloads, code=SLOW_STOP)
    child = pool.children[workload.id].process
    async with sessions() as session:
        service = radar_module.RadarOrchestrationService(session)
        started = time.monotonic()
        deleting = asyncio.create_task(service.delete_radar_service(service_id))
        async with asyncio.timeout(10):
            while True:
                async with sessions() as observer:
                    row = await observer.get(RadarWorkload, workload.id)
                    if row is not None and row.desired == "stop":
                        break
                await asyncio.sleep(0.01)
        async with asyncio.timeout(1), sessions.begin() as concurrent:
            await lock_collection_configuration(concurrent)
            row = await concurrent.get(MonitoringService, service_id)
            assert row is not None and row.active and row.desired_state == "deleted"
            row.operational_updated_at = datetime.now(UTC)
        assert await deleting
        assert time.monotonic() - started >= 1.5
        # The claim went only after the child had ended.
        assert child.returncode == 0
    async with sessions() as session:
        assert await session.get(MonitoringService, service_id) is None
        assert await session.get(RadarWorkload, workload.id) is None


@pytest.mark.asyncio
async def test_a_stop_keeps_the_claim_while_no_replica_confirms_it(
    lifecycle_database, pool_workloads, monkeypatch
):
    """A replica that holds the lease but never answers keeps the claim."""
    monkeypatch.setenv("TACTIC_RADAR_STOP_TIMEOUT_SECONDS", "1")
    sessions = lifecycle_database
    workloads, pool = pool_workloads
    service_id, workload = await running_monitor(sessions, workloads)
    # The replica keeps its lease but stops looking at its rows.
    pool.renew = pool.reap = pool.claim = _no_op
    async with sessions.begin() as session:
        await session.execute(
            update(RadarWorkload)
            .where(RadarWorkload.id == workload.id)
            .values(lease_expires_at=datetime.now(UTC) + timedelta(minutes=5))
        )
    async with sessions() as session:
        service = radar_module.RadarOrchestrationService(session)
        assert await service.delete_radar_service(service_id) is False
    async with sessions() as session:
        retained = await session.get(MonitoringService, service_id)
        assert retained is not None and retained.active
        assert retained.desired_state == "deleted"
        assert await session.get(RadarWorkload, workload.id) is not None


async def _no_op():
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_change", ["catalogue", "monitor"])
async def test_collection_edit_revalidates_revision_after_unlocked_real_stop(
    lifecycle_database,
    pool_workloads,
    monkeypatch,
    concurrent_change,
):
    from tests.support.system_document import document

    sessions = lifecycle_database
    workloads, _ = pool_workloads
    monkeypatch.setattr(
        collection_monitors, "get_async_session_local", lambda: sessions
    )
    monkeypatch.setattr(
        system_collection,
        "get_system_live_settings",
        lambda: SystemLiveSettings(SYSTEM_LIVE_ALLOWED_HOSTS=["localhost"]),
    )
    async with sessions() as session:
        initial = document()
        initial.streams.append(
            initial.streams[0].model_copy(
                update={"id": "humidity", "payload_pointer": "/humidity"}
            )
        )
        saved = await SystemService(session).save(
            SystemChange(expected_revision=0, document=initial), actor="review"
        )
        saved = await SystemService(session).apply_collection(
            SystemCollectionChange(
                expected_revision=saved.revision,
                expected_collection_revision=saved.runtime.collection_revision,
                stream_ids=["temperature-1", "humidity"],
                policy=CollectionPolicy(mode="original"),
            ),
            actor="review",
        )
        await session.commit()
    service_id, _ = await pending_monitor(sessions, workloads)
    async with sessions() as session:
        await RadarLifecycleController(session, workloads).complete_creation(service_id)
    temperature_topic = saved.runtime.bindings["temperature-1"]["accepted_topic"]
    async with sessions.begin() as session:
        monitor = await session.get(MonitoringService, service_id)
        monitor.topics = [temperature_topic]
        monitor.launch_config = launch_for_reading(
            monitor.service_name, temperature_topic, "temperature-1"
        )
    entered, release = asyncio.Event(), asyncio.Event()
    original_stop = RadarWorkloadManager.request_stop

    async def delayed_stop(self, workload_id):
        await original_stop(self, workload_id)
        entered.set()
        await release.wait()

    monkeypatch.setattr(RadarWorkloadManager, "request_stop", delayed_stop)
    edit = saved.document.model_copy(deep=True)
    for stream in edit.streams:
        stream.payload_pointer = "/changed"

    async def change_inputs():
        async with sessions() as session:
            try:
                result = await SystemService(session).save(
                    SystemChange(
                        expected_revision=saved.revision,
                        document=edit,
                        pause_affected_monitors=True,
                    ),
                    actor="first",
                )
                await session.commit()
                return result
            except Exception:
                await session.rollback()
                raise

    task = asyncio.create_task(change_inputs())
    await asyncio.wait_for(entered.wait(), 10)
    try:
        async with asyncio.timeout(2), sessions() as session:
            latest = await SystemService(session).read()
            if concurrent_change == "catalogue":
                renamed = latest.document.model_copy(deep=True)
                renamed.label = "Concurrent save"
                await SystemService(session).save(
                    SystemChange(expected_revision=latest.revision, document=renamed),
                    actor="second",
                )
            else:
                await lock_collection_configuration(session)
                topic = latest.runtime.bindings["humidity"]["accepted_topic"]
                await radar_module.RadarOrchestrationService(
                    session
                )._assert_topics_available(
                    topics=[topic], service_name="new-pending", reading_ids=["humidity"]
                )
                session.add(
                    MonitoringService(
                        id="new-pending",
                        service_name="new-pending",
                        topics=[topic],
                        launch_config=launch_for_reading(
                            "new-pending", topic, "humidity"
                        ),
                        desired_state="running",
                    )
                )
            await session.commit()
    finally:
        release.set()
    expected = (
        "changed while monitors stopped"
        if concurrent_change == "catalogue"
        else "new monitor started"
    )
    with pytest.raises(ConflictError, match=expected):
        await task
    async with sessions() as session:
        latest = await SystemService(session).read()
        monitor = await session.get(MonitoringService, service_id)
        if concurrent_change == "catalogue":
            assert latest.document.label == "Concurrent save"
        else:
            assert (await session.get(MonitoringService, "new-pending")).active
        assert latest.document.streams[0].payload_pointer != "/changed"
        assert not monitor.active and monitor.desired_state == "stopped"
