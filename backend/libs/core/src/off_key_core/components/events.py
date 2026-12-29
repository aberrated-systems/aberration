"""Read input lanes and terminal events in both record and stream mode."""

import math
from collections.abc import Iterator, Mapping, Sequence
from typing import Any


def missing_inputs(
    ports: Mapping[str, Any], inputs: Mapping[str, Sequence[str]]
) -> Iterator[str]:
    """Report each required lane missing after the host applied its hold policy."""
    for input_id, columns in inputs.items():
        raw = ports.get(input_id)
        values = raw if isinstance(raw, list) else (raw,)
        for lane, column in enumerate(columns):
            value = values[lane] if lane < len(values) else None
            if (
                not isinstance(value, int | float)
                or isinstance(value, bool)
                or not math.isfinite(value)
            ):
                yield column


def wired_sources(graph: Mapping[str, Any]) -> frozenset[str]:
    wires = graph.get("wires")
    if not isinstance(wires, list):
        return frozenset()
    return frozenset(
        wire["from"]
        for wire in wires
        if isinstance(wire, dict) and isinstance(wire.get("from"), str)
    )


def _is_event(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("reason"), str)
        and isinstance(value.get("strength"), int | float)
        and not isinstance(value.get("strength"), bool)
        and math.isfinite(value["strength"])
    )


def _event_record(port: str, lane: int, value: dict[str, Any]) -> dict[str, Any]:
    record: dict[str, Any] = {
        "port": port,
        "lane": lane,
        "reason": value["reason"],
        "strength": float(value["strength"]),
    }
    evidence_from = value.get("evidence_from")
    evidence_to = value.get("evidence_to")
    if isinstance(evidence_from, int) and not isinstance(evidence_from, bool):
        record["evidence_from"] = evidence_from
    if isinstance(evidence_to, int) and not isinstance(evidence_to, bool):
        record["evidence_to"] = evidence_to
    return record


def terminal_events(
    ports: Mapping[str, Any],
    *,
    wired_sources: frozenset[str],
    event_ports: set[str] | None = None,
) -> list[dict[str, Any]]:
    """One firing per output lane, excluding events consumed by another step."""
    fired: list[dict[str, Any]] = []
    for port, value in ports.items():
        if "." not in port or value is None or port in wired_sources:
            continue
        if event_ports is not None and port not in event_ports:
            continue
        if _is_event(value):
            fired.append(_event_record(port, 0, value))
        elif isinstance(value, list):
            for lane, item in enumerate(value):
                if _is_event(item):
                    fired.append(_event_record(port, lane, item))
    return fired
