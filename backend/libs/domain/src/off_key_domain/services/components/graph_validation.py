"""Static checks against available component cards, without executing components."""

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from typing import Any

from off_key_core.schemas.component_graph import GraphDocument, GraphNode

from ...errors import ValidationError


@dataclass
class GraphArtifacts:
    wasm: dict[str, bytes]
    component_ids: list[str]
    warnings: list[str]


def _setting_problem(kind: dict[str, Any], value: Any) -> str | None:
    if "boolean" in kind:
        return None if isinstance(value, bool) else "a boolean"
    if "choice" in kind:
        options = kind["choice"]["options"]
        return None if value in options else f"one of {options}"
    key = "integer" if "integer" in kind else "number"
    bounds = kind[key]
    numeric = type(value) is int or (key == "number" and type(value) is float)
    if numeric and bounds["min"] <= value <= bounds["max"]:
        return None
    return f"{key} between {bounds['min']} and {bounds['max']}"


def _check_node(node: GraphNode, path: str, card: dict[str, Any]) -> None:
    name, version = node["component"].split("@")
    if version != card["version"]:
        raise ValidationError(
            f"{path}.component must be {name}@{card['version']} for this digest."
        )
    settings = {setting["name"]: setting["kind"] for setting in card["settings"]}
    for key, value in node.get("settings", {}).items():
        if key not in settings:
            raise ValidationError(
                f"{path}.settings.{key} is unknown. "
                f"Available settings are {list(settings)}."
            )
        if reason := _setting_problem(settings[key], value):
            raise ValidationError(f"{path}.settings.{key} requires {reason}.")


def _port(
    cards: dict[str, dict[str, Any] | None], ref: str, side: str, path: str
) -> str:
    node, port = ref.split(".")
    if node not in cards:
        raise ValidationError(f"{path} refers to unknown node {node!r}.")
    card = cards[node]
    if card is not None:
        available = [item["name"] for item in card[side]]
        if port not in available:
            raise ValidationError(
                f"{path} cannot use {ref!r}. {node} has {side} {available}."
            )
    return node


def _feeds(
    graph: GraphDocument, cards: dict[str, dict[str, Any] | None]
) -> tuple[dict[str, str], list[str]]:
    inputs = {item["id"] for item in graph["inputs"]}
    order = TopologicalSorter({node: set() for node in cards})
    feeds: dict[str, str] = {}
    for i, wire in enumerate(graph["wires"]):
        path = f"graph.wires.{i}"
        source, target = wire["from"], wire["to"]
        destination = _port(cards, target, "inputs", f"{path}.to")
        if target in feeds:
            raise ValidationError(f"{path}.to gives {target} more than one wire.")
        if "." in source:
            parent = _port(cards, source, "outputs", f"{path}.from")
            order.add(destination, parent)
        elif source not in inputs:
            raise ValidationError(
                f"{path}.from must be an input ID or a node.port output."
            )
        feeds[target] = source
    try:
        return feeds, list(order.static_order())
    except CycleError as exc:
        raise ValidationError(
            f"graph.wires form a cycle through {exc.args[1]}."
        ) from exc


@dataclass(frozen=True)
class _Outlet:
    kind: str
    width: int | None

    def instances(self, source: str, target: str, port: dict[str, Any]) -> int:
        expected = port["type"]
        if self.kind != expected and (self.kind, expected) != ("value", "features"):
            raise ValidationError(
                f"graph.wires connects {source} ({self.kind}) to {target}, "
                f"which needs {expected}."
            )
        if port["shape"] == "joint":
            if expected != "features" and self.width != 1:
                raise ValidationError(
                    f"graph.wires must feed one {expected} to {target}."
                )
            return 1
        if self.width is None:
            raise ValidationError(
                f"graph.wires must connect the vector from {source} to a joint port."
            )
        return self.width


def _check_ports(
    node: str, card: dict[str, Any], feeds: dict[str, str], outlets: dict[str, _Outlet]
) -> None:
    instances = 1
    unknown_width = False
    for port in card["inputs"]:
        target = f"{node}.{port['name']}"
        if target not in feeds:
            raise ValidationError(f"graph.wires needs a wire to {target}.")
        source = feeds[target]
        if source in outlets:
            width = outlets[source].instances(source, target, port)
            if width > 1 and instances > 1 and width != instances:
                raise ValidationError(
                    f"graph.wires gives {node} widths {width} and {instances}."
                )
            instances = max(instances, width)
        elif port["shape"] != "joint":
            unknown_width = True
    for port in card["outputs"]:
        ref = f"{node}.{port['name']}"
        joint = port["shape"] == "joint"
        if joint and instances > 1:
            raise ValidationError(
                f"graph.wires cannot fan out {node} with joint output {ref}."
            )
        vector = joint and port["type"] == "features"
        if unknown_width and not vector:
            continue
        outlets[ref] = _Outlet(port["type"], None if vector else instances)


def check_graph(graph: GraphDocument, components: dict[str, dict[str, Any]]) -> None:
    """Check graph structure and every port and setting whose card is known."""
    outlets = {
        item["id"]: _Outlet("features", len(item["readings"]))
        if "readings" in item
        else _Outlet("value", 1)
        for item in graph["inputs"]
    }
    if len(outlets) != len(graph["inputs"]):
        raise ValidationError("graph.inputs must each have a unique id.")
    cards: dict[str, dict[str, Any] | None] = {}
    for i, node in enumerate(graph["nodes"]):
        if node["id"] in outlets or node["id"] in cards:
            raise ValidationError(f"graph.nodes.{i}.id is already used.")
        card = components.get(node["component"].split("@")[0])
        if card is not None:
            _check_node(node, f"graph.nodes.{i}", card)
        cards[node["id"]] = card
    feeds, order = _feeds(graph, cards)
    for key in order:
        card = cards[key]
        if card is not None:
            _check_ports(key, card, feeds, outlets)
