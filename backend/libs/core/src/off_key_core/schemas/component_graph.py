"""The pinned JSON document passed unchanged to the graph host."""

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from pydantic import AfterValidator, BeforeValidator, ConfigDict, Field, with_config

GraphId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]
GraphBindings = Annotated[
    dict[
        str, Annotated[list[Annotated[str, Field(pattern=r"\S")]], Field(min_length=1)]
    ],
    Field(min_length=1, max_length=32),
]


class GraphReading(TypedDict):
    source: str
    entity: str
    field: str


def _multiple(items: list[GraphReading]) -> list[GraphReading]:
    if len(items) < 2:
        raise ValueError("Use reading for one value or readings for two or more.")
    return items


class GraphInput(TypedDict):
    """Use either reading or readings."""

    id: GraphId
    reading: NotRequired[GraphReading]
    readings: NotRequired[
        Annotated[list[GraphReading], AfterValidator(_multiple), Field(min_length=2)]
    ]


def _one_source(item: GraphInput) -> GraphInput:
    if ("reading" in item) == ("readings" in item):
        raise ValueError(
            "Supply either reading or readings, with source, entity and field."
        )
    return item


def _component(value: Any) -> str:
    if (
        not isinstance(value, str)
        or value.count("@") != 1
        or not value.split("@")[1].strip()
    ):
        raise ValueError(
            "Use name@version from the card and put wasm_digest in digest."
        )
    return value


class GraphNode(TypedDict):
    id: GraphId
    component: Annotated[
        str,
        Field(
            pattern=r"^[a-z0-9][a-z0-9-]{0,62}@[^@\s]+$",
            description="name@card.version",
        ),
        BeforeValidator(_component),
    ]
    digest: Annotated[
        str,
        Field(
            pattern=r"^sha256:[0-9a-f]{64}$", description="wasm_digest or host digest"
        ),
    ]
    settings: NotRequired[dict[str, Any]]


GraphWire = TypedDict(
    "GraphWire",
    {
        "from": Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)?$")],
        "to": Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$")],
    },
)


@with_config(ConfigDict(extra="forbid"))
class GraphDocument(TypedDict):
    format: Literal["aberration.graph/1"]
    title: str
    inputs: Annotated[
        list[Annotated[GraphInput, AfterValidator(_one_source)]], Field(min_length=1)
    ]
    nodes: Annotated[list[GraphNode], Field(min_length=1)]
    wires: list[GraphWire]


def input_widths(graph: GraphDocument) -> dict[str, int]:
    return {
        item["id"]: len(item["readings"]) if "readings" in item else 1
        for item in graph["inputs"]
    }


def check_bindings(graph: GraphDocument, bindings: GraphBindings) -> None:
    widths = input_widths(graph)
    if widths.keys() != bindings.keys():
        raise ValueError(f"bindings must match the graph inputs {list(widths)}.")
    for key, width in widths.items():
        if len(bindings[key]) != width:
            raise ValueError(f"bindings.{key} needs {width} ID(s) in reading order.")
