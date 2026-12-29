"""A gateway with a component build sandbox, recorded inputs and a shadow monitor."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest_asyncio
from off_key_api_gateway.providers import (
    get_catalogue_data_service,
    get_component_library,
    get_radar_orchestration_service,
)
from off_key_core.auth.agents import agent_key_digest, new_agent_key
from off_key_core.config.components import ComponentSettings
from off_key_core.db.dojo import DojoDataset, DojoLabel, DojoPoint, DojoSeries
from off_key_core.db.models import (
    Agent,
    AgentOwner,
    ComponentPolicyRule,
    ComponentPromotion,
    ComponentReplay,
    DeploymentMaintenance,
    DesignConversation,
    DesignMessage,
    GraphRun,
    GraphRunChunk,
    GraphRunSnapshot,
    HostedAgent,
    LibraryComponent,
    MemberRole,
    MonitoringEvidence,
    MonitorReview,
    Telemetry,
    User,
)
from off_key_core.schemas.system import SystemSnapshot
from off_key_domain.services.components.library import ComponentLibrary
from off_key_domain.services.components.sandbox import Built, Ran, Sandbox
from off_key_domain.services.data import CatalogueDataService
from sqlalchemy import MetaData, update

from tests.support.env import set_auth_env
from tests.support.gateway import gateway_app, returning
from tests.support.http import asgi_client
from tests.support.tokens import access_token

PATH = "/v1/components"
KEY = new_agent_key()
OTHER_KEY = new_agent_key()
SOURCE = "use aberration_guest::prelude::*;\n// v1\ncomponent!(Drift);\n"
CARD = {
    "title": "Slow drift",
    "description": "Fires when the level creeps.",
    "role": "rule",
    "category": "drift",
    "version": "0.1.0",
    "inputs": [
        {"name": "x", "description": "", "type": "features", "shape": "per-feature"}
    ],
    "outputs": [
        {
            "name": "level",
            "description": "",
            "type": "features",
            "shape": "per-feature",
        },
        {"name": "fired", "description": "", "type": "event", "shape": "per-feature"},
    ],
    "settings": [
        {
            "name": "threshold",
            "kind": {"number": {"min": -100, "max": 100, "default": 4}},
        }
    ],
    "learns": False,
}


class FakeSandbox(Sandbox):
    """Builds every source whose text does not say `broken`; replays by rule."""

    def __init__(self):
        super().__init__(ComponentSettings())
        self.replays: list[dict[str, Any]] = []
        self.fail_at: int | None = None

    async def build(self, source: str, version: str) -> Built:
        if "broken" in source:
            return Built(False, "src/lib.rs:2:1: error: expected item", 0.2)
        return Built(
            True, "", 0.4, b"\0asm-" + source.encode(), CARD | {"version": version}
        )

    async def replay(self, wasm, csv, settings, fuel) -> Ran:
        rows = [line.split(",") for line in csv.splitlines()[1:]]
        self.replays.append({"rows": len(rows), "settings": settings})
        ran = Ran(seconds=0.05)
        for index, (time, value, *_) in enumerate(rows):
            if self.fail_at is not None and index == self.fail_at:
                ran.failure = (
                    f"at tick {index} (time {time}): the component failed: "
                    "<script>alert(1)</script>"
                )
                break
            fired = (
                {"reason": "level crept up", "strength": 2.5}
                if float(value) > 40
                else None
            )
            ran.lines.append(
                {
                    "time": int(time),
                    "outputs": {"level": float(value), "fired": fired},
                    "fuel": 1000 + index,
                }
            )
        return ran

    async def replay_graph(
        self, graph, artifacts, csv, fuel, *, host_call_handler=None
    ):
        ran = Ran(seconds=0.1)
        ran.lines.append({"format": "aberration.recording/1", "host": "1.2.3"})
        for index, row in enumerate(csv.splitlines()[1:]):
            time, *cells = row.split(",")
            if index == self.fail_at:
                ran.failure = f"at tick {index} (time {time}): out of fuel"
                break
            values = [float(cell) if cell else None for cell in cells]
            ports = {"x": values if len(values) > 1 else values[0]}
            threshold = graph["nodes"][0].get("settings", {}).get("threshold", 4)
            if values[0] == threshold:
                ports["rule.fired"] = {"reason": "high", "strength": 2}
            ran.lines.append({"time": int(time), "ports": ports})
        return ran


@pytest_asyncio.fixture
async def library(member_database, monkeypatch):
    set_auth_env(monkeypatch)
    engine, sessions = member_database
    async with engine.begin() as connection:
        for table in (
            Agent,
            AgentOwner,
            HostedAgent,
            DesignConversation,
            DesignMessage,
            LibraryComponent,
            ComponentReplay,
            DeploymentMaintenance,
            DojoDataset,
            GraphRunSnapshot,
            GraphRun,
            GraphRunChunk,
            MonitorReview,
            ComponentPromotion,
            ComponentPolicyRule,
        ):
            await connection.run_sync(table.__table__.create)
        await connection.run_sync(Telemetry.__table__.to_metadata(MetaData()).create)
    async with sessions() as session:
        await session.execute(
            update(MemberRole)
            .where(MemberRole.id == "user")
            .values(permissions=["manage_monitors"])
        )
        members = [
            User(
                id=index,
                email=f"m{index}@example.test",
                hashed_password="h",
                role=role,
                is_active=True,
                is_verified=True,
                session_version=0,
            )
            for index, role in ((1, "user"), (2, "admin"))
        ]
        session.add_all(members)
        session.add_all(
            [
                Agent(
                    id=10,
                    name="Claude Code",
                    key_hash=agent_key_digest(KEY),
                    key_hint="abcd",
                ),
                Agent(
                    id=11,
                    name="Other",
                    key_hash=agent_key_digest(OTHER_KEY),
                    key_hint="efgh",
                ),
            ]
        )
        now = datetime.now(UTC)
        session.add_all(
            Telemetry(
                reading_id="oven/temperature",
                timestamp=now - timedelta(minutes=100 - minute),
                value=30.0 + minute / 5,
            )
            for minute in range(100)
        )
        await session.commit()
    app = gateway_app(sessions=sessions)
    sandbox = FakeSandbox()

    async def with_sandbox():
        async with sessions() as session:
            yield ComponentLibrary(session, sandbox)
            await session.commit()

    app.dependency_overrides[get_component_library] = with_sandbox
    headers = {
        "member": {"Authorization": f"Bearer {access_token(members[0])}"},
        "admin": {"Authorization": f"Bearer {access_token(members[1])}"},
        "key": {"Authorization": f"Bearer {KEY}"},
        "other key": {"Authorization": f"Bearer {OTHER_KEY}"},
    }
    return SimpleNamespace(app=app, sessions=sessions, headers=headers, sandbox=sandbox)


async def write(client, by, source=SOURCE, name="slow-drift", **extra):
    return await client.post(
        PATH, json={"name": name, "source": source, **extra}, headers=by
    )


@pytest_asyncio.fixture
async def graph(library, monkeypatch):
    monkeypatch.setattr(
        "off_key_domain.services.components.library.get_component_settings",
        lambda: ComponentSettings(COMPONENT_REPLAY_TICKS=6),
    )
    by = library.headers["key"]
    async with asgi_client(library.app) as client:
        draft = (await write(client, by)).json()
        built = await client.post(f"{PATH}/{draft['id']}/build", headers=by)
    return {
        "format": "aberration.graph/1",
        "title": "Slow drift",
        "inputs": [
            {
                "id": "x",
                "readings": [
                    {"source": "plant", "entity": "motor", "field": name}
                    for name in ("a", "b")
                ],
            }
        ],
        "nodes": [
            {
                "id": "rule",
                "component": "slow-drift@0.1.0",
                "digest": built.json()["wasm_digest"],
            }
        ],
        "wires": [{"from": "x", "to": "rule.x"}],
    }


@pytest_asyncio.fixture
async def graph_dataset(library, graph, member_database):
    engine, sessions = member_database
    async with engine.begin() as connection:
        for row in (DojoSeries, DojoPoint, DojoLabel):
            await connection.run_sync(row.__table__.create)

    def at(second):
        return datetime(2026, 1, 1, 0, 0, second, tzinfo=UTC)

    async with sessions.begin() as session:
        session.add(
            DojoDataset(
                id="d",
                name="Run",
                created_by_agent_id=10,
                origin="csv",
                start_at=at(0),
                end_at=at(5),
            )
        )
        await session.flush()
        for i, (name, times) in enumerate((("a", range(3, 6)), ("b", range(0, 6, 2)))):
            session.add(
                DojoSeries(
                    id=name,
                    name=name,
                    dataset_id="d",
                    position=i,
                    point_count=len(times),
                    start_at=at(times[0]),
                    end_at=at(times[-1]),
                )
            )
            session.add_all(
                DojoPoint(series_id=name, timestamp=at(t), value=t) for t in times
            )
        session.add_all(
            DojoLabel(id=str(t), dataset_id="d", start_at=at(t), end_at=at(t + 1))
            for t in (0, 4)
        )

    return {"graph": graph, "bindings": {"x": ["a", "b"]}, "dataset_id": "d"}


async def shadow_monitor(library, member_database):
    engine, sessions = member_database
    async with engine.begin() as connection:
        await connection.run_sync(
            MonitoringEvidence.__table__.to_metadata(MetaData()).create
        )
    snapshot = SystemSnapshot.model_validate(
        {
            "revision": 1,
            "storage_origin": "saved",
            "document": {
                "brokers": [{"id": "broker", "label": "MQTT", "host": "localhost"}],
                "readings": [
                    {
                        "id": rid,
                        "label": rid,
                        "broker_id": "broker",
                        "topic": f"site/{rid}",
                    }
                    for rid in ("a", "b")
                ],
            },
        }
    )

    async def data():
        async with sessions() as session:
            yield CatalogueDataService(session, snapshot)

    monitor = AsyncMock()
    monitor.get_radar_service.return_value = {
        "id": "shadow",
        "status": True,
        "stream_ids": ["a", "b"],
        "shadow": True,
    }
    app = library.app
    app.dependency_overrides[get_catalogue_data_service] = data
    app.dependency_overrides[get_radar_orchestration_service] = returning(monitor)
    return monitor.get_radar_service.return_value
