"""Load bounded graph inputs and account for what reached the host."""

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from off_key_core.db.dojo import DojoDataset, DojoPoint, DojoSeries
from off_key_core.db.models import Telemetry
from off_key_core.schemas.component_graph import GraphDocument, input_widths
from off_key_core.schemas.components import (
    GraphReplayCoverage,
    GraphReplayCreate,
    ReplayInputCoverage,
    ReplayWindow,
)
from off_key_core.utils.timestamps import as_utc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ...errors import NotFoundError, ValidationError
from ..dojo.labels import dataset_labels
from .replay_limits import validate_dataset_replay
from .replays import input_columns, readings_csv, replay_window

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
MILLISECOND = timedelta(milliseconds=1)


def _dataset_millis(timestamp: datetime) -> int:
    return (as_utc(timestamp) - EPOCH) // MILLISECOND


@dataclass
class Column:
    values: list[tuple[int, float]]
    binding: str | None = None
    truncated_from: int | None = None

    def coverage(self, missing: int) -> ReplayInputCoverage:
        loaded = available = None
        if self.values:
            first, last = self.values[0][0], self.values[-1][0]
            loaded = replay_window(first, last)
            available = replay_window(
                self.truncated_from if self.truncated_from is not None else first, last
            )
        return ReplayInputCoverage(
            binding=self.binding,
            available=available,
            loaded=loaded,
            loaded_values=len(self.values),
            truncated=self.truncated_from is not None,
            missing_ticks=missing,
        )


@dataclass
class GraphInputs:
    columns: dict[str, Column]
    requested: ReplayWindow | None
    per_input_limit: int | None = None
    labels: list[tuple[int, int]] | None = None
    inline_times: list[int] | None = None

    def validate_dataset(self, graph: GraphDocument) -> None:
        validate_dataset_replay(
            graph,
            list(input_widths(graph).items()),
            {name: col.values for name, col in self.columns.items()},
        )

    def csv(self, max_stale_ms: int | None) -> tuple[str, list[int]]:
        return readings_csv(
            list(self.columns),
            {name: col.values for name, col in self.columns.items()},
            max_stale_ms=max_stale_ms,
            row_times=self.inline_times,
        )

    def coverage(
        self,
        summary: dict[str, Any],
        loaded_ticks: int,
        tick_limit: int,
        max_stale_ms: int | None,
    ) -> GraphReplayCoverage:
        inputs = {
            name: col.coverage(summary["missing_ticks"][name])
            for name, col in self.columns.items()
        }
        windows = [c.available for c in inputs.values() if c.available is not None]
        available = (
            ReplayWindow(
                start=min(w.start for w in windows), end=max(w.end for w in windows)
            )
            if windows
            else None
        )
        requested = self.requested or available
        assert requested is not None
        truncated = any(c.truncated for c in inputs.values())
        incomplete = summary["alarms"].unavailable_ticks
        notes = []
        if truncated:
            notes.append(
                "The per-input limit kept only the newest values. Inspect earlier "
                "points with get_values or get_dataset_values and replay that period "
                "in a smaller Dojo dataset."
            )
        if any(c.available != requested for c in inputs.values()):
            notes.append(
                "Some inputs do not span the request. Check each available range and "
                "the recording cadence before drawing conclusions."
            )
        if summary["ticks"] < loaded_ticks:
            notes.append(
                "Execution stopped early. Check the failure and the last executed tick."
            )
        if summary["alarms"].warmup_ticks:
            notes.append("The requested warm-up ticks were excluded from evaluation.")
        if incomplete:
            notes.append(
                "Ticks with missing inputs were excluded. Check input timing "
                "and use max_stale_ms only if the previous value is still valid."
            )
        if not summary["scored_ticks"]:
            notes.append(
                "No tick was eligible for scoring. This run cannot evaluate detection."
            )
        return GraphReplayCoverage(
            requested=requested,
            available=available,
            tick_limit=tick_limit,
            per_input_limit=self.per_input_limit,
            truncated=truncated,
            max_stale_ms=max_stale_ms,
            loaded_ticks=loaded_ticks,
            executed=summary["executed"],
            scored=summary["scored"],
            scored_ticks=summary["scored_ticks"],
            incomplete_ticks=incomplete,
            scored_firings=summary["scored_firings"],
            inputs=inputs,
            notes=notes,
        )


def history_query(reading_id: str, start: datetime, end: datetime):
    return select(Telemetry.timestamp, Telemetry.value).where(
        Telemetry.reading_id == reading_id,
        Telemetry.timestamp >= start,
        Telemetry.timestamp <= end,
        Telemetry.value > -math.inf,
        Telemetry.value < math.inf,
    )


async def _load_column(
    session: AsyncSession,
    ref: str,
    limit: int,
    *,
    series_id: str | None = None,
    history: ReplayWindow | None = None,
) -> Column:
    if history is not None:
        query = history_query(ref, history.start, history.end)
        timestamp = Telemetry.timestamp
    else:
        query = select(DojoPoint.timestamp, DojoPoint.value).where(
            DojoPoint.series_id == series_id,
            DojoPoint.value > -math.inf,
            DojoPoint.value < math.inf,
        )
        timestamp = DojoPoint.timestamp
    rows = (
        await session.execute(query.order_by(timestamp.desc()).limit(limit + 1))
    ).all()
    if not rows:
        raise ValidationError(f"{ref} has no recorded numbers in the requested period.")
    truncated_from = None
    if len(rows) > limit:
        if series_id is not None:
            raise ValidationError(
                "The bound series exceed the replay budget. "
                "Choose a smaller dataset or bind fewer readings."
            )
        earliest = await session.scalar(
            query.with_only_columns(timestamp).order_by(timestamp).limit(1)
        )
        truncated_from = _dataset_millis(earliest or rows[-1][0])
    return Column(
        values=[
            (_dataset_millis(t), float(value))
            for t, value in reversed(rows[:limit])
            if value is not None
        ],
        binding=ref,
        truncated_from=truncated_from,
    )


async def dataset_series(
    session: AsyncSession, dataset_id: str, refs: Iterable[str]
) -> tuple[DojoDataset, dict[str, str]]:
    """Resolve bindings from metadata without touching observations or labels."""
    dataset = await session.get(DojoDataset, dataset_id)
    if dataset is None:
        raise NotFoundError(f"No Dojo dataset {dataset_id}")
    series = await session.scalars(
        select(DojoSeries).where(DojoSeries.dataset_id == dataset.id)
    )
    by_ref = {
        ref: row.id
        for row in series
        for ref in (row.id, row.name, row.reading_id)
        if ref
    }
    for ref in refs:
        if ref not in by_ref:
            raise ValidationError(
                f"Dataset {dataset.id} has no series matching binding {ref!r}."
            )
    return dataset, by_ref


async def _dataset_inputs(
    session: AsyncSession,
    dataset_id: str,
    bindings: dict[str, str],
    limit: int,
) -> GraphInputs:
    dataset, by_ref = await dataset_series(session, dataset_id, bindings.values())
    columns = {}
    for name, ref in bindings.items():
        columns[name] = await _load_column(session, ref, limit, series_id=by_ref[ref])
        limit -= len(columns[name].values)
    labels = [
        (_dataset_millis(label.start_at), _dataset_millis(label.end_at))
        for label in await dataset_labels(session, dataset.id)
    ]
    requested = None
    if dataset.start_at is not None and dataset.end_at is not None:
        requested = replay_window(
            _dataset_millis(dataset.start_at), _dataset_millis(dataset.end_at)
        )
    return GraphInputs(columns, requested, labels=labels)


def _inline_row(row: str, idx: int, width: int) -> tuple[int, list[float | None]]:
    parts = row.split(",")
    if len(parts) != width:
        raise ValidationError(
            f"readings_csv row {idx} has {len(parts)} columns, expected {width}."
        )
    try:
        return int(parts[0]), [
            float(cell) if cell.strip() else None for cell in parts[1:]
        ]
    except ValueError as exc:
        raise ValidationError(
            f"readings_csv row {idx} needs integer milliseconds and numeric values."
        ) from exc


def parse_inline_readings_csv(
    raw_csv: str, expected_inputs: list[tuple[str, int]], max_ticks: int
) -> GraphInputs:
    names = [
        name for key, width in expected_inputs for name in input_columns(key, width)
    ]
    lines = [line.strip() for line in raw_csv.splitlines() if line.strip()]
    if len(lines) < 2:
        raise ValidationError(
            "readings_csv must include a header row and at least one data row."
        )
    header = ["time", *names]
    if [cell.strip() for cell in lines[0].split(",")] != header:
        raise ValidationError(
            "readings_csv header must match graph inputs exactly. "
            f"Expected {','.join(header)}"
        )
    if len(lines) - 1 > max_ticks:
        raise ValidationError(
            f"readings_csv has {len(lines) - 1} ticks. The maximum is {max_ticks}."
        )
    times: list[int] = []
    columns = {name: Column([]) for name in names}
    for idx, row in enumerate(lines[1:], start=2):
        time, values = _inline_row(row, idx, len(header))
        if times and time <= times[-1]:
            raise ValidationError(
                f"readings_csv row {idx} must follow the previous time."
            )
        times.append(time)
        for name, value in zip(names, values, strict=True):
            if value is not None and math.isfinite(value):
                columns[name].values.append((time, value))
    try:
        requested = replay_window(times[0], times[-1])
    except (ValueError, OverflowError, OSError) as exc:
        raise ValidationError(
            "readings_csv times must be valid UTC milliseconds."
        ) from exc
    return GraphInputs(columns, requested, inline_times=times)


async def load_graph_inputs(
    session: AsyncSession,
    request: GraphReplayCreate,
    tick_limit: int,
    end: datetime,
) -> GraphInputs:
    expected = list(input_widths(request.graph).items())
    if request.readings_csv is not None:
        return parse_inline_readings_csv(request.readings_csv, expected, tick_limit)
    assert request.bindings is not None
    bindings = {
        name: ref
        for key, width in expected
        for name, ref in zip(
            input_columns(key, width), request.bindings[key], strict=True
        )
    }
    limit = tick_limit // len(bindings)
    if limit < 1:
        raise ValidationError(
            "The replay tick limit must allow at least one value per input."
        )
    if request.dataset_id is not None:
        return await _dataset_inputs(session, request.dataset_id, bindings, tick_limit)
    requested = ReplayWindow(start=end - timedelta(days=request.days), end=end)
    columns = {
        name: await _load_column(session, ref, limit, history=requested)
        for name, ref in bindings.items()
    }
    return GraphInputs(columns, requested, limit)
