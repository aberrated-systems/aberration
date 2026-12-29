"""Refuse lossy or oversized Dojo replays before expanding the input table.

The graph host stores every scheduled window before batching. Four million
values occupy about 61 MiB as Rust Option<f64>, excluding row metadata.
"""

import math
from collections.abc import Mapping, Sequence
from typing import Any

from off_key_core.components import (
    WINDOW_SCORER_NAME,
    HostBuiltinSpec,
    lookup_host_builtin,
)
from off_key_core.schemas.forecast import MAX_BATCH_SIZE, MAX_REQUEST_VALUES

from ...errors import ValidationError
from .replays import _wire_parents
from .sandbox import MAX_HOST_CALLS

MAX_ALIGNED_CELLS = 1_000_000
MAX_WINDOW_VALUES = 4_000_000
MIN_MODEL_CONTEXT = 16


def _model_window_bounds(
    model: HostBuiltinSpec, settings: Mapping[str, Any], ticks: int, width: int
) -> tuple[int, int]:
    """Both models warm up on MIN_MODEL_CONTEXT observed ticks.

    The scorer includes the current tick. The forecaster uses only prior ticks.
    """
    config: dict[str, int] = {}
    for spec in model.card["settings"]:
        if "integer" in spec["kind"]:
            name = spec["name"]
            value = settings.get(name, spec["kind"]["integer"]["default"])
            if type(value) is not int or value < 1:
                raise ValidationError(f"{model.name} needs a positive integer {name}.")
            config[name] = value
    size = min(ticks, config["context"])
    ready = ticks - MIN_MODEL_CONTEXT
    if model.name == WINDOW_SCORER_NAME:
        return math.ceil(max(0, ready + 1) / config["stride"]), size * width
    stride = min(config["stride"], config["horizon"])
    return math.ceil(max(0, ready) / stride) * width, size


def validate_dataset_replay(
    graph: Mapping[str, Any],
    inputs: Sequence[tuple[str, int]],
    columns: Mapping[str, Sequence[tuple[int, float]]],
) -> None:
    """Estimate a full table using the widest input for indirect model wires."""
    times: set[int] = set()
    for name, points in columns.items():
        stamps = {t for t, _ in points}
        if len(stamps) != len(points):
            raise ValidationError(
                f"Input {name!r} has multiple values in the same millisecond. "
                "Choose a dataset with one value per millisecond in each series."
            )
        times.update(stamps)
    if len(times) * sum(width for _, width in inputs) > MAX_ALIGNED_CELLS:
        raise ValidationError(
            f"The aligned dataset exceeds {MAX_ALIGNED_CELLS:,} cells. "
            "Choose a smaller dataset or bind fewer readings."
        )
    widths = dict(inputs)
    widest = max(widths.values())
    parents = _wire_parents(graph)
    calls = 0
    for node in graph["nodes"]:
        model = lookup_host_builtin(node["component"].split("@", 1)[0])
        if model is None:
            continue
        parent = parents.get(str(node.get("id")), "")
        width = widths.get(parent, widest)
        settings = node.get("settings", {})
        if not isinstance(settings, Mapping):
            raise ValidationError(f"{model.name} settings must be an object.")
        windows, size = _model_window_bounds(model, settings, len(times), width)
        calls += math.ceil(windows / MAX_BATCH_SIZE)
        if calls > MAX_HOST_CALLS:
            raise ValidationError(
                f"The replay could exceed {MAX_HOST_CALLS} model calls. "
                "Increase stride or choose a smaller dataset."
            )
        if min(windows, MAX_BATCH_SIZE) * size > MAX_REQUEST_VALUES:
            raise ValidationError(
                f"A model batch could exceed {MAX_REQUEST_VALUES:,} values. "
                "Reduce context or bind fewer readings."
            )
        if windows * size > MAX_WINDOW_VALUES:
            raise ValidationError(
                f"{model.name} could exceed {MAX_WINDOW_VALUES:,} window values. "
                "Reduce context, increase stride or choose a smaller dataset."
            )
