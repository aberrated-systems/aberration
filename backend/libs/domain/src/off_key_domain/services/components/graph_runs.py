"""Immutable inputs, results and time-addressable graph recordings."""

import json
import os
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from typing import Any
from uuid import uuid4

from off_key_core.db.models import (
    Agent,
    DojoDataset,
    GraphRun,
    GraphRunChunk,
    GraphRunSnapshot,
    User,
)
from off_key_core.schemas.components import (
    GraphRecordingPage,
    GraphRecordingQuery,
    GraphRecordingTick,
    GraphReplayView,
    GraphRunView,
)
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...errors import ConflictError, ForbiddenError, ValidationError
from ..dojo.labels import dataset_row, labels_hidden
from .graph_inputs import GraphInputs

_INPUTS = TypeAdapter(GraphInputs)
CHUNK_TICKS = 256
PAGE_BYTES = 48_000


@dataclass(frozen=True)
class GraphRunAccess:
    caller: User | Agent
    may_use_dojo: bool

    def check_dataset(self, dataset_id: str | None) -> None:
        if dataset_id is not None and not self.may_use_dojo:
            raise ForbiddenError("A dataset replay needs the use_dojo permission.")


def inputs_digest(csv: str) -> str:
    return "sha256:" + sha256(csv.encode()).hexdigest()


def freeze_inputs(
    inputs: GraphInputs,
    csv: str,
    dataset_id: str | None,
    bindings: dict[str, list[str]] | None,
    tick_limit: int,
    max_stale_ms: int | None,
) -> GraphRunSnapshot:
    return GraphRunSnapshot(
        id=str(uuid4()),
        dataset_id=dataset_id,
        bindings=bindings,
        tick_limit=tick_limit,
        max_stale_ms=max_stale_ms,
        inputs_digest=inputs_digest(csv),
        inputs=zlib.compress(_INPUTS.dump_json(inputs), level=1),
    )


async def thaw_inputs(
    session: AsyncSession, snapshot: GraphRunSnapshot
) -> tuple[GraphInputs, str, list[int]]:
    await session.refresh(snapshot, ["inputs"])
    inputs = _INPUTS.validate_json(zlib.decompress(snapshot.inputs))
    csv, times = inputs.csv(snapshot.max_stale_ms)
    if inputs_digest(csv) != snapshot.inputs_digest:
        raise ConflictError(
            "This runtime could not reproduce the original inputs. "
            "Inspect the saved run or use its original runtime revision."
        )
    return inputs, csv, times


async def visible_result(
    session: AsyncSession, caller: User | Agent, result: GraphReplayView
) -> GraphReplayView:
    """Apply the current dataset policy even to previously scored results."""
    if result.dataset_id is not None and isinstance(caller, Agent):
        dataset = await session.get(
            DojoDataset, result.dataset_id, populate_existing=True
        )
        if dataset is None or labels_hidden(dataset, caller):
            return result.model_copy(
                update={
                    "label_evaluation": None,
                    "manifest": result.manifest.model_copy(
                        update={"labels_digest": None}
                    ),
                }
            )
    return result


async def run_view(
    session: AsyncSession,
    caller: User | Agent,
    run: GraphRun,
    snapshot: GraphRunSnapshot,
) -> GraphRunView:
    return GraphRunView(
        id=run.id,
        source_run_id=run.source_run_id,
        graph=run.graph,
        created_at=run.created_at,
        requested_by=run.requested_by,
        bindings=snapshot.bindings,
        inputs_digest=snapshot.inputs_digest,
        runtime_revision=run.runtime_revision,
        host_version=run.host_version,
        fuel=run.fuel,
        ports=run.ports,
        result=await visible_result(
            session, caller, GraphReplayView.model_validate(run.result)
        ),
    )


def _chunk(run_id: str, ticks: list[dict[str, Any]]) -> GraphRunChunk:
    data = json.dumps(ticks, separators=(",", ":"), allow_nan=False).encode()
    return GraphRunChunk(
        run_id=run_id,
        start_ms=ticks[0]["time"],
        end_ms=ticks[-1]["time"],
        data=zlib.compress(data, level=1),
    )


def _chunks(run_id: str, lines: list[dict[str, Any]]) -> Iterator[GraphRunChunk]:
    ticks = []
    for line in lines:
        if isinstance(line.get("time"), int) and isinstance(line.get("ports"), dict):
            ticks.append({"time": line["time"], "ports": line["ports"]})
            if len(ticks) == CHUNK_TICKS:
                yield _chunk(run_id, ticks)
                ticks = []
    if ticks:
        yield _chunk(run_id, ticks)


async def save_run(
    session: AsyncSession,
    snapshot: GraphRunSnapshot,
    result: GraphReplayView,
    lines: list[dict[str, Any]],
    *,
    source_run_id: str | None,
    graph: dict[str, Any],
    component_ids: list[str],
    requested_by: str,
    agent_id: int | None,
    fuel: int,
) -> None:
    """Write all parts of an execution in the same transaction."""
    if snapshot.dataset_id is not None:
        await dataset_row(session, snapshot.dataset_id, lock=True)
    if source_run_id is None:
        session.add(snapshot)
        await session.flush()
    header = next(
        (row for row in lines if row.get("format") == "aberration.recording/1"), {}
    )
    ports = {
        key
        for row in lines
        if isinstance(row.get("ports"), dict)
        for key in row["ports"]
    }
    run = GraphRun(
        id=result.run_id,
        snapshot_id=snapshot.id,
        source_run_id=source_run_id,
        graph=graph,
        component_ids=component_ids,
        requested_by=requested_by,
        requested_by_agent_id=agent_id,
        runtime_revision=os.environ.get("OFF_KEY_REVISION") or "unknown",
        host_version=header.get("host"),
        fuel=fuel,
        ports=sorted(ports),
        result=result.model_dump(mode="json", exclude={"recording"}),
    )
    session.add(run)
    await session.flush()
    session.add_all(_chunks(run.id, lines))
    await session.flush()


def recording_page(
    run_id: str, chunks: list[bytes], query: GraphRecordingQuery
) -> GraphRecordingPage:
    page = GraphRecordingPage(run_id=run_id, ticks=[], next_start_ms=None)
    remaining = PAGE_BYTES
    for data in chunks:
        for tick in json.loads(zlib.decompress(data)):
            time = tick["time"]
            if query.start_ms is not None and time < query.start_ms:
                continue
            if query.end_ms is not None and time > query.end_ms:
                return page
            ports = tick["ports"]
            if query.ports:
                ports = {key: ports.get(key) for key in query.ports}
            row = GraphRecordingTick(time=time, ports=ports)
            remaining -= len(json.dumps(row.model_dump(), separators=(",", ":"))) + 1
            if len(page.ticks) == query.limit or remaining < 0:
                if not page.ticks:
                    raise ValidationError(
                        "One tick exceeds the page budget. Select fewer ports."
                    )
                page.next_start_ms = time
                return page
            page.ticks.append(row)
    return page


async def read_recording(
    session: AsyncSession, run: GraphRun, query: GraphRecordingQuery
) -> GraphRecordingPage:
    """Seek to the first relevant chunk and read at most one more for continuation."""
    if query.ports and set(query.ports).difference(run.ports):
        raise ValidationError("Select port names from the saved run's ports.")
    statement = select(GraphRunChunk.data).where(GraphRunChunk.run_id == run.id)
    if query.start_ms is not None:
        statement = statement.where(GraphRunChunk.end_ms >= query.start_ms)
    if query.end_ms is not None:
        statement = statement.where(GraphRunChunk.start_ms <= query.end_ms)
    chunks = await session.scalars(statement.order_by(GraphRunChunk.end_ms).limit(2))
    return recording_page(run.id, list(chunks), query)
