"""A graph score must describe a complete replay of the selected inputs."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from off_key_core.components import HOST_BUILTINS, TIMESTRAL_NAME, WINDOW_SCORER_NAME
from off_key_core.config.components import ComponentSettings
from off_key_core.db.dojo import DojoDataset, DojoLabel, DojoPoint, DojoSeries
from off_key_core.db.models import Agent, User
from off_key_core.schemas.components import GraphReplayCreate
from off_key_domain.errors import ValidationError
from off_key_domain.services.components.graph_inputs import Column, GraphInputs
from off_key_domain.services.components.graph_runs import GraphRunAccess
from off_key_domain.services.components.graph_validation import GraphArtifacts
from off_key_domain.services.components.library import ComponentLibrary
from off_key_domain.services.components.replay_limits import validate_dataset_replay
from off_key_domain.services.components.sandbox import Ran
from sqlalchemy import create_engine, insert
from sqlalchemy.orm import Session

READING = {"source": "plant", "entity": "oven", "field": "temperature"}
GRAPH = {
    "format": "aberration.graph/1",
    "title": "Temperature",
    "inputs": [{"id": "x", "reading": READING}],
    "nodes": [{"id": "r", "component": "rule@1", "digest": "sha256:" + "f" * 64}],
    "wires": [{"from": "x", "to": "r.x"}],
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
        db.scalars.side_effect = session.scalars
        db.add = session.add
        db.get.side_effect = session.get
        sandbox = AsyncMock()
        library = ComponentLibrary(db, sandbox=sandbox)
        library._resolve_graph_artifacts = AsyncMock(
            return_value=GraphArtifacts({}, [], [])
        )
        request = GraphReplayCreate(
            graph=GRAPH, dataset_id="data", bindings={"x": ["sensor"]}
        )
        with patch(
            "off_key_domain.services.components.graph_runs.save_run", AsyncMock()
        ):
            yield library, sandbox, request, dataset
    engine.dispose()


def recording(*times):
    return Ran(
        lines=[
            {
                "time": time,
                "ports": {
                    "x": time / 1000,
                    "r.event": {"reason": "high", "strength": 1}
                    if time == 1000
                    else None,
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
        await library.replay_graph(GraphRunAccess(User(), True), request)
    sandbox.replay_graph.assert_not_awaited()


async def test_dataset_replay_refuses_two_values_in_the_same_millisecond(dataset):
    library, sandbox, request, _ = dataset
    await library.session.execute(
        insert(DojoPoint).values(series_id="sensor", timestamp=at(1.0005), value=7)
    )
    sandbox.replay_graph.return_value = recording(1000, 2000, 3000)
    with pytest.raises(ValidationError, match="same millisecond"):
        await library.replay_graph(GraphRunAccess(User(), True), request)
    sandbox.replay_graph.assert_not_awaited()


async def test_uneven_series_can_share_a_tick_at_the_value_limit(dataset, monkeypatch):
    library, sandbox, _, _ = dataset
    monkeypatch.setattr(
        "off_key_domain.services.components.library.get_component_settings",
        lambda: ComponentSettings(COMPONENT_REPLAY_TICKS=5),
    )
    await library.session.execute(
        insert(DojoSeries).values(id="y", dataset_id="data", name="rpm", position=1)
    )
    await library.session.execute(
        insert(DojoPoint),
        [
            {"series_id": "sensor", "timestamp": at(1.001), "value": 4},
            {"series_id": "y", "timestamp": at(1.0005), "value": 7},
        ],
    )
    request = GraphReplayCreate(
        graph=GRAPH | {"inputs": [{"id": "x", "readings": [READING, READING]}]},
        dataset_id="data",
        bindings={"x": ["sensor", "y"]},
    )
    sandbox.replay_graph.return_value = recording(1000, 1001, 2000, 3000)
    assert (await library.replay_graph(GraphRunAccess(User(), True), request)).passed
    assert sandbox.replay_graph.await_args.args[2].splitlines()[1:3] == [
        "1000,1.0,7.0",
        "1001,4.0,",
    ]
    await library.session.execute(
        insert(DojoPoint).values(series_id="y", timestamp=at(2), value=6)
    )
    with pytest.raises(ValidationError, match="smaller dataset"):
        await library.replay_graph(GraphRunAccess(User(), True), request)
    sandbox.replay_graph.assert_awaited_once()


def model_request(width, model, **settings):
    builtin = HOST_BUILTINS[model]
    return GraphReplayCreate(
        graph={
            **GRAPH,
            "inputs": [
                {"id": "x", "reading": READING}
                if width == 1
                else {"id": "x", "readings": [READING] * width}
            ],
            "nodes": [
                {
                    "id": "score",
                    "component": builtin.component,
                    "digest": builtin.digest,
                    "settings": settings,
                }
            ],
            "wires": [{"from": "x", "to": "score.x"}],
        },
        dataset_id="data",
        bindings={"x": [str(i) for i in range(width)]},
        max_stale_ms=86_400_000,
    )


@pytest.mark.parametrize(
    "width, ticks, model, settings, reason",
    [
        (16, 160_000, WINDOW_SCORER_NAME, {}, "aligned"),
        (1, 16_400, WINDOW_SCORER_NAME, {}, "model calls"),
        (2, 8_209, TIMESTRAL_NAME, {"horizon": 1}, "model calls"),
        (4, 3_000, WINDOW_SCORER_NAME, {"context": 2048}, "window values"),
        (64, 400, WINDOW_SCORER_NAME, {"context": 256, "stride": 2}, "batch"),
    ],
)
async def test_dataset_replay_bounds_expanded_work_before_inference(
    dataset, monkeypatch, width, ticks, model, settings, reason
):
    library, sandbox, _, _ = dataset
    request = model_request(width, model, **settings)
    times = [(i, 1.0) for i in range(ticks)]
    columns = {
        f"x[{i}]" if width > 1 else "x": times if not i else times[:1000]
        for i in range(width)
    }
    monkeypatch.setattr(
        "off_key_domain.services.components.graph_inputs._dataset_inputs",
        AsyncMock(
            return_value=GraphInputs({k: Column(v) for k, v in columns.items()}, None)
        ),
    )
    monkeypatch.setattr(
        "off_key_domain.services.components.library.resolve_inference_urls",
        lambda: ("", ""),
    )
    with pytest.raises(ValidationError, match=reason):
        await library.replay_graph(GraphRunAccess(User(), True), request)
    sandbox.replay_graph.assert_not_awaited()


@pytest.mark.parametrize("ticks", [16, 79])
def test_model_call_limit_counts_separate_batches_per_node(monkeypatch, ticks):
    monkeypatch.setattr(
        "off_key_domain.services.components.replay_limits.MAX_HOST_CALLS", 1
    )
    graph = model_request(1, WINDOW_SCORER_NAME).graph
    columns = {"x": [(i, 1.0) for i in range(ticks)]}
    validate_dataset_replay(graph, [("x", 1)], columns)
    graph["nodes"].append(graph["nodes"][0] | {"id": "second"})
    graph["wires"].append({"from": "x", "to": "second.x"})
    with pytest.raises(ValidationError, match="model calls"):
        validate_dataset_replay(graph, [("x", 1)], columns)


async def test_only_the_input_wired_to_the_model_counts_toward_its_windows(
    dataset, monkeypatch
):
    library, sandbox, _, _ = dataset
    request = model_request(1, TIMESTRAL_NAME, context=2048, stride=2)
    request.graph["inputs"].append({"id": "y", "readings": [READING] * 16})
    request.bindings["y"] = ["sensor"] * 16
    ticks = range(2500)
    columns = {"x": [(i, 1.0) for i in ticks]}
    columns.update({f"y[{i}]": [(0, 1.0)] for i in range(16)})
    monkeypatch.setattr(
        "off_key_domain.services.components.graph_inputs._dataset_inputs",
        AsyncMock(
            return_value=GraphInputs({k: Column(v) for k, v in columns.items()}, None)
        ),
    )
    monkeypatch.setattr(
        "off_key_domain.services.components.library.resolve_inference_urls",
        lambda: ("http://forecast.test", ""),
    )
    monkeypatch.setattr(
        "off_key_domain.services.components.library.ensure_remote_models", AsyncMock()
    )
    sandbox.replay_graph.return_value = recording(*ticks)
    assert (await library.replay_graph(GraphRunAccess(User(), True), request)).passed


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
    result = await library.replay_graph(GraphRunAccess(User(), True), request)
    assert result.passed
    assert result.label_evaluation.total_labels == result.label_evaluation.caught == 1
    assert result.label_evaluation.recall == 1
    assert result.manifest.labels_digest is not None
    hidden = await library.replay_graph(GraphRunAccess(Agent(), True), request)
    assert hidden.label_evaluation is None
    assert hidden.manifest.labels_digest is None


@pytest.mark.parametrize(
    "ran",
    [
        recording(1000),
        recording(1000, 2000, 2000),
        recording(1000, 2000, 1500),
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
    result = await library.replay_graph(GraphRunAccess(User(), True), request)
    assert not result.passed
    assert result.failure is not None
    if "failure" in ran.lines[-1]:
        assert result.failure.reason == "out of fuel"
        assert result.failure.tick == 1
    assert result.label_evaluation is None
    assert result.fired_per_day is None
    assert result.alarms.episodes_per_day is None


async def test_submillisecond_dataset_window_does_not_emit_false_coverage_note(dataset):
    library, sandbox, request, data = dataset
    data.start_at = at(1.0004)
    data.end_at = at(3.0004)
    sandbox.replay_graph.return_value = recording(1000, 2000, 3000)
    result = await library.replay_graph(GraphRunAccess(User(), True), request)
    assert result.passed
    assert not any("do not span" in note for note in result.coverage.notes)
