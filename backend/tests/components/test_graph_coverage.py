"""A graph score must describe a complete replay of the selected inputs."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from off_key_core.config.components import ComponentSettings
from off_key_core.db.dojo import DojoDataset, DojoLabel, DojoPoint, DojoSeries
from off_key_core.db.models import Agent, User
from off_key_core.schemas.components import GraphReplayCreate
from off_key_domain.errors import ValidationError
from off_key_domain.services.components.library import ComponentLibrary
from off_key_domain.services.components.sandbox import Ran
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

GRAPH = {
    "format": "aberration.graph/1",
    "inputs": [{"id": "x", "reading": {}}],
    "nodes": [],
    "wires": [],
}


def at(second):
    return datetime.fromtimestamp(second, UTC)


@pytest.fixture
def dataset():
    engine = create_engine("sqlite://")
    for model in (DojoDataset, DojoSeries, DojoPoint, DojoLabel):
        model.__table__.create(engine)
    with Session(engine) as session:
        dataset = DojoDataset(id="data", name="test", origin="csv", source={})
        session.add_all(
            [
                dataset,
                DojoSeries(
                    id="sensor",
                    dataset_id="data",
                    name="temperature",
                    position=0,
                    point_count=3,
                ),
                *[
                    DojoPoint(series_id="sensor", timestamp=at(i), value=i)
                    for i in [1, 2, 3]
                ],
                DojoLabel(
                    id="early", dataset_id="data", start_at=at(1), end_at=at(1.5)
                ),
                DojoLabel(
                    id="outside", dataset_id="data", start_at=at(8), end_at=at(9)
                ),
            ]
        )
        session.flush()
        db = AsyncMock()
        db.execute.side_effect = session.execute
        db.get.side_effect = session.get
        sandbox = AsyncMock()
        library = ComponentLibrary(db, sandbox=sandbox)
        library._resolve_graph_artifacts = AsyncMock(return_value={})
        request = GraphReplayCreate(
            graph=GRAPH, dataset_id="data", bindings={"x": ["sensor"]}
        )
        yield library, sandbox, request, dataset
    engine.dispose()


def recording(*times):
    return Ran(
        lines=[
            {
                "time": time,
                "ports": {
                    "r.event": {"reason": "high", "strength": 1}
                    if time == 1000
                    else None
                },
            }
            for time in times
        ]
    )


async def test_dataset_replay_refuses_a_truncated_input_before_running(
    dataset, monkeypatch
):
    library, sandbox, request, _ = dataset
    monkeypatch.setattr(
        "off_key_domain.services.components.library.get_component_settings",
        lambda: ComponentSettings(COMPONENT_REPLAY_TICKS=2),
    )
    sandbox.replay_graph.return_value = recording(2000, 3000)
    with pytest.raises(ValidationError, match="smaller dataset"):
        await library.replay_graph(User(), request)
    sandbox.replay_graph.assert_not_awaited()


async def test_only_labels_in_the_replayed_window_are_scored_and_holdouts_stay_hidden(
    dataset, monkeypatch
):
    library, sandbox, request, data = dataset
    monkeypatch.setattr(
        "off_key_domain.services.components.library.get_component_settings",
        lambda: ComponentSettings(COMPONENT_REPLAY_TICKS=3),
    )
    sandbox.replay_graph.return_value = recording(1000, 2000, 3000)
    data.source = {"labels_hidden": True}
    result = await library.replay_graph(User(), request)
    assert result.passed
    assert result.label_evaluation.total_labels == result.label_evaluation.caught == 1
    assert result.label_evaluation.recall == 1
    assert (await library.replay_graph(Agent(), request)).label_evaluation is None


@pytest.mark.parametrize(
    "ran",
    [
        recording(1000),
        recording(1000, 2000, 2000),
        Ran(lines=recording(1000, 2000, 3000).lines, failure="host failed"),
        Ran(
            lines=[
                *recording(1000).lines,
                {"failure": {"tick": 1, "time": 2000, "reason": "out of fuel"}},
            ]
        ),
    ],
)
async def test_partial_or_failed_replays_do_not_publish_quality_metrics(dataset, ran):
    library, sandbox, request, _ = dataset
    sandbox.replay_graph.return_value = ran
    result = await library.replay_graph(User(), request)
    assert not result.passed
    assert result.failure is not None
    if "failure" in ran.lines[-1]:
        assert result.failure.reason == "out of fuel"
        assert result.failure.tick == 1
    assert result.label_evaluation is None
    assert result.fired_per_day is None
