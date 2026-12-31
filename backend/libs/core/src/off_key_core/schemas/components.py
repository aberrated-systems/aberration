"""The component library as members, agents and the chat see it.

A component version is a draft an agent or a member wrote in Rust, its card
once built, the replays it was tested in and the promotions it went through.
Everything a component says about itself (its card, its outputs, the
compiler's messages about its source) is the component's own words: shown as
plain text, never followed.
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from ..models.pipeline_digest import digest
from .alarm_review import AlarmPolicy, AlarmReview
from .component_graph import GraphBindings, GraphDocument, check_bindings
from .conversations import Identifier
from .devices import FeatureAttribution
from .pipelines import BoundInput

Stage = Literal["draft", "tested", "reviewed", "live"]
Target = Literal["shadow", "live"]
Level = Literal["ask", "reviewer", "automatic"]
ComponentRole = Literal["transform", "model", "calibrator", "rule", "post-processing"]
ComponentName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{1,62}$")]
MAX_SOURCE = 200_000


class ComponentGraphExecutionConfig(BaseModel):
    """A pinned aberration.graph/1 document and its live reading bindings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    graph: dict[str, Any]
    bindings: list[BoundInput] = Field(min_length=1)
    # Ordered input_key list per graph input id (matches graph["inputs"] lanes).
    input_lanes: dict[str, list[str]] = Field(min_length=1)
    max_stale_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    fuel: int = Field(default=10_000_000, ge=1_000, le=1_000_000_000)
    held_seconds: dict[str, float] = Field(default_factory=dict)
    # Optional overrides for local/test runs; defaults to COMPONENT_HOST / library dir.
    host_command: list[str] | None = None
    library_dir: str | None = None

    @model_validator(mode="after")
    def validate_graph_and_lanes(self) -> "ComponentGraphExecutionConfig":
        if self.graph.get("format") != "aberration.graph/1":
            raise ValueError("Component graph format must be 'aberration.graph/1'")
        bound_keys = {item.input_key for item in self.bindings}
        for input_id, keys in self.input_lanes.items():
            if not keys:
                raise ValueError(f"Graph input {input_id!r} must bind at least one key")
            missing = [key for key in keys if key not in bound_keys]
            if missing:
                raise ValueError(
                    f"Graph input {input_id!r} references unbound keys: {missing}"
                )
        return self

    @property
    def fingerprint(self) -> str:
        return digest(
            self.model_dump(
                mode="json",
                exclude={"host_command", "library_dir"},
            )
        )


class ComponentGraphMonitorCreate(BaseModel):
    """Start a live or shadow monitor running a pinned `aberration.graph/1` graph."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=120, strict=True)
    graph: dict[str, Any] = Field(description="Pinned aberration.graph/1 document.")
    bindings: dict[str, list[str]] = Field(
        min_length=1,
        description="Ordered catalogue reading IDs for each graph input ID.",
    )
    max_stale_ms: int | None = Field(
        default=None,
        ge=0,
        le=86_400_000,
        description="Hold-last stale input limit in milliseconds.",
    )
    shadow: bool = Field(
        default=False,
        description=(
            "Shadow monitors learn and score without raising alarms and may run "
            "'tested' components."
        ),
    )
    fuel: int = Field(default=10_000_000, ge=1_000, le=1_000_000_000)


class ComponentGraphMonitorStarted(BaseModel):
    """Confirmation returned when a component-graph monitor is started."""

    monitor_id: str
    display_name: str
    reading_ids: list[str]
    shadow: bool
    stage: str
    pending_models: list[str] = Field(
        default_factory=list,
        description=(
            "Pretrained model checkpoints whose download was triggered or is still "
            "in progress on the model service."
        ),
    )


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ComponentDraft(_Body):
    name: ComponentName = Field(
        description=(
            "The component's name in the library, lowercase with dashes, such as "
            "slow-drift-rule. A new name starts at version 1."
        )
    )
    source: str = Field(
        min_length=1,
        max_length=MAX_SOURCE,
        description=(
            "The whole `src/lib.rs`: a type that implements `Component`, its card "
            "and `component!(Type);`, as in the template get_component_template gives."
        ),
    )
    parent_id: Identifier | None = Field(
        default=None,
        description=(
            "For a new version of an existing name: the id of its latest version."
        ),
    )
    conversation_id: Identifier | None = Field(
        default=None, description="The chat the draft came from."
    )


class VersionRef(BaseModel):
    id: str
    version: int
    stage: Stage
    created_at: datetime


class LibraryComponentSummary(BaseModel):
    id: str = Field(description="sha256 of the name and source: the version's id.")
    name: str
    version: int
    stage: Stage
    title: str | None = Field(description="The card's title, once built.")
    role: ComponentRole | None
    build_state: Literal["unbuilt", "built", "failed"]
    written_by: Literal["agent", "member"]
    author_name: str
    parent_id: str | None
    wasm_digest: str | None = Field(
        description="sha256 of the built .wasm, which a graph names."
    )
    created_at: datetime


class FiredAt(BaseModel):
    time: int = Field(description="Milliseconds since the epoch.")
    port: str
    lane: int = Field(default=0, ge=0, description="Zero-based feature index.")
    evidence_from: int | None = None
    evidence_to: int | None = None
    reason: str
    strength: float | None
    attributions: list[FeatureAttribution] = Field(
        default_factory=list,
        description=(
            "Per-sensor attributions at this firing when produced by a "
            "multivariate model."
        ),
    )


class Fuel(BaseModel):
    median: int
    p99: int
    max: int
    budget: int = Field(description="The fuel one tick may burn.")
    series: list[tuple[int, int]] = Field(
        description="The most fuel a tick burned, per time bucket."
    )


class ReplaySummary(BaseModel):
    fired: list[FiredAt] = Field(description="The first events and alarms.")
    fired_count: int
    inputs: dict[str, list[tuple[int, float, float]]] = Field(
        description="Each input's lowest and highest value per time bucket."
    )
    outputs: dict[str, list[tuple[int, float, float]]] = Field(
        description="Each numeric output's lowest and highest value per bucket."
    )
    fuel: Fuel | None


class ReplayFailure(BaseModel):
    tick: int | None
    time: int | None
    reason: str


class ReplayCreate(_Body):
    reading_id: Identifier | None = Field(
        default=None, description="The reading the one input port replays."
    )
    bindings: dict[str, Identifier] | None = Field(
        default=None,
        max_length=16,
        description="Or: input port name to reading id, one per input port.",
    )
    days: int = Field(
        default=7, ge=1, le=14, description="How many days of recorded values."
    )
    settings: dict[str, Any] = Field(
        default_factory=dict,
        description="Settings by name; the card's defaults fill in.",
    )
    max_stale_ms: int | None = Field(
        default=None,
        ge=0,
        le=86_400_000,
        description=(
            "Hold each input port's latest fresh value across ticks until it is "
            "older than this many milliseconds; unset leaves missing cells empty."
        ),
    )


class ReplayView(BaseModel):
    id: str
    component_id: str
    bindings: dict[str, str]
    settings: dict[str, Any]
    start: datetime
    end: datetime
    ticks: int
    passed: bool = Field(description="Whether every tick ran without a failure.")
    failure: ReplayFailure | None
    summary: ReplaySummary
    seconds: float
    requested_by: str
    created_at: datetime


class ReplayRef(BaseModel):
    id: str
    ticks: int
    passed: bool
    fired_count: int
    created_at: datetime


class GraphValidationRequest(_Body):
    graph: GraphDocument
    bindings: GraphBindings = Field(
        description="Ordered reading IDs or dataset series per input ID."
    )
    dataset_id: Identifier | None = None

    @model_validator(mode="after")
    def bound_inputs(self) -> "GraphValidationRequest":
        check_bindings(self.graph, self.bindings)
        return self


class ComponentPinStatus(BaseModel):
    """Current promotion stage of one exact library version visible to the caller."""

    component_id: str
    name: str
    wasm_digest: str
    stage: Stage
    shadow_action: Literal["replay_component"] | None
    live_action: Literal["replay_component", "request_component_review"] | None


class GraphComponentEligibility(BaseModel):
    """Library promotion status. Launch also checks grants, readings and runtime."""

    shadow_eligible: bool
    live_eligible: bool
    pins: list[ComponentPinStatus]
    unavailable_component_ids: list[str]


class GraphValidationView(BaseModel):
    valid: Literal[True] = True
    input_widths: dict[str, int]
    warnings: list[str]
    component_eligibility: GraphComponentEligibility


class GraphReplayCreate(_Body):
    alarm_policy: AlarmPolicy = Field(default_factory=AlarmPolicy)
    graph: GraphDocument
    bindings: GraphBindings | None = Field(
        default=None,
        description=(
            "Ordered reading IDs or dataset series per input ID. "
            "Optional with readings_csv."
        ),
    )
    readings_csv: str | None = Field(
        default=None,
        max_length=2_000_000,
        description=(
            "Optional inline readings CSV (`time,<input>,...`) for replaying "
            "composer recordings on the server without catalogue bindings."
        ),
    )
    dataset_id: Identifier | None = Field(
        default=None,
        description=(
            "Optional Dojo dataset id to replay against instead of live telemetry "
            "history; enables fault-injected replay and label scoring."
        ),
    )
    days: int = Field(
        default=7,
        ge=1,
        le=14,
        description="Days of recorded telemetry to replay when dataset_id is omitted.",
    )
    max_stale_ms: int | None = Field(
        default=None,
        ge=0,
        le=86_400_000,
        description=(
            "Hold each input's latest fresh value across ticks until older than "
            "this many milliseconds."
        ),
    )
    include_recording: bool = Field(
        default=False,
        description=(
            "When true, include the full `aberration.recording/1` NDJSON recording "
            "so the composer can inspect every port across every tick."
        ),
    )

    @model_validator(mode="after")
    def bound_inputs(self) -> "GraphReplayCreate":
        if self.dataset_id is not None and self.readings_csv is not None:
            raise ValueError("Pass either readings_csv or dataset_id.")
        if self.bindings is not None:
            check_bindings(self.graph, self.bindings)
        elif self.readings_csv is None:
            raise ValueError("Provide bindings for every input or pass readings_csv.")
        return self


class ReplayWindow(BaseModel):
    """Bounds in UTC. There can be gaps between the endpoints."""

    start: datetime
    end: datetime


class ReplayInputCoverage(BaseModel):
    """One graph input column before alignment, then its missing observations."""

    binding: str | None
    available: ReplayWindow | None
    loaded: ReplayWindow | None
    loaded_values: int
    truncated: bool
    missing_ticks: int = Field(
        description="Executed ticks missing this input after holding."
    )


class GraphReplayCoverage(BaseModel):
    """Coverage of a graph replay, independent of label visibility."""

    requested: ReplayWindow
    available: ReplayWindow | None = Field(
        description="First to last finite value across inputs before the budget cut."
    )
    tick_limit: int
    per_input_limit: int | None
    truncated: bool = Field(
        description="The budget dropped older values of at least one input."
    )
    max_stale_ms: int | None
    loaded_ticks: int
    executed: ReplayWindow | None
    scored: ReplayWindow | None
    scored_ticks: int = Field(
        description="Ticks with all inputs present and fresh after warm-up."
    )
    incomplete_ticks: int
    scored_firings: int = Field(description="Events and alarms on scored ticks.")
    inputs: dict[str, ReplayInputCoverage] = Field(
        description="By graph column, e.g. flow or pumps[0]."
    )
    notes: list[str]


class GraphReplayLabels(BaseModel):
    total_labels: int = Field(description="Visible intervals containing a scored tick.")
    excluded_labels: list[ReplayWindow] = Field(
        description="Visible intervals without a scored tick, excluded from recall."
    )
    caught: int
    missed: int
    unmatched_firings: int = Field(
        description="Scored events outside any observed label. Their status is unknown."
    )
    labelled_firing_fraction: float | None = Field(
        description="Share of scored events inside an observed label."
    )
    detection_delays_seconds: list[float]
    precision: float | None = Field(
        description="Unknown if any firing is unlabelled or there are no scored events."
    )
    recall: float | None


class GraphReplayManifest(BaseModel):
    """The executed graph, input fingerprints and runtime observed during replay."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format: Literal["aberration.experiment/1"] = "aberration.experiment/1"
    graph: dict[str, Any]
    graph_digest: str | None = Field(
        description="Canonical graph digest from the recording header, when available."
    )
    host: str | None
    core_revision: str | None
    source: Literal["inline", "dataset", "history"]
    dataset_id: str | None
    bindings: dict[str, list[str]] | None
    input_digest: str = Field(
        description="SHA-256 of the exact UTF-8 CSV given to the host."
    )
    labels_digest: str | None = Field(
        description="Digest of visible label intervals overlapping the replay window."
    )
    max_stale_ms: int | None
    fuel: int
    model_revisions: dict[str, str | None] = Field(
        description="Model IDs and revisions returned by successful inference calls."
    )


class GraphReplayView(BaseModel):
    manifest: GraphReplayManifest
    run_id: str = Field(description="Reopen the run or replay its frozen inputs by ID.")
    ticks: int = Field(
        description="Ticks returned by the host, including incomplete inputs."
    )
    passed: bool = Field(description="Whether every loaded tick ran without a failure.")
    failure: ReplayFailure | None
    coverage: GraphReplayCoverage
    alarms: AlarmReview
    fired_count: int
    fired_per_day: float | None = Field(
        description="Terminal events on scored ticks per evaluated day."
    )
    dataset_id: str | None
    start: datetime = Field(description="First loaded tick.")
    end: datetime = Field(description="Last loaded tick.")
    seconds: float
    label_evaluation: GraphReplayLabels | None = Field(
        default=None,
        description="Detection metrics against the Dojo dataset's visible labels.",
    )
    fired: list[FiredAt] = Field(
        description="The first events and alarms, including incomplete ticks."
    )
    peak_attributions: list[FeatureAttribution] = Field(
        default_factory=list,
        description=(
            "Per-sensor attributions at the highest-scoring attributed tick "
            "of the replay."
        ),
    )
    recording: str | None = Field(
        default=None,
        description=(
            "Full `aberration.recording/1` NDJSON lines when `include_recording` "
            "was requested."
        ),
    )


class GraphRunView(BaseModel):
    """Frozen graph, input identity, execution provenance and original result."""

    id: str
    source_run_id: str | None
    created_at: datetime
    requested_by: str
    graph: dict[str, Any]
    bindings: dict[str, list[str]] | None
    inputs_digest: str = Field(
        description="SHA-256 of the aligned CSV sent to the host."
    )
    runtime_revision: str
    host_version: str | None
    fuel: int
    ports: list[str]
    result: GraphReplayView
    component_eligibility: GraphComponentEligibility


class GraphRunEvidence(BaseModel):
    run_id: str
    graph_digest: str | None
    runtime_revision: str
    host_version: str | None
    fuel: int
    passed: bool
    truncated: bool
    scored: ReplayWindow | None
    alarms: AlarmReview


class GraphRunComparison(BaseModel):
    inputs_digest: str
    max_stale_ms: int | None
    requested: ReplayWindow
    selected: GraphRunEvidence
    baseline: GraphRunEvidence
    differences: list[str] = Field(
        description="Conditions that prevent comparing episode counts."
    )
    episode_delta: int | None = Field(
        description="Selected minus baseline episodes under matching conditions."
    )


class GraphRunReplay(_Body):
    graph: GraphDocument | None = Field(
        default=None,
        description=(
            "A pinned graph with the same ordered input IDs and widths. "
            "Omit to repeat the original."
        ),
    )


class GraphRecordingQuery(_Body):
    start_ms: int | None = Field(default=None, ge=-(2**63), le=2**63 - 1)
    end_ms: int | None = Field(default=None, ge=-(2**63), le=2**63 - 1)
    ports: list[str] | None = Field(default=None, min_length=1, max_length=16)
    limit: int = Field(default=50, ge=1, le=200)

    @model_validator(mode="after")
    def ordered(self) -> "GraphRecordingQuery":
        if (
            self.start_ms is not None
            and self.end_ms is not None
            and self.start_ms > self.end_ms
        ):
            raise ValueError("start_ms must be no later than end_ms.")
        return self


class GraphRecordingTick(BaseModel):
    time: int = Field(description="Event time in Unix milliseconds.")
    ports: dict[str, Any]


class GraphRecordingPage(BaseModel):
    run_id: str
    ticks: list[GraphRecordingTick]
    next_start_ms: int | None = Field(
        description="First unreturned time within the request. Pass it as start_ms."
    )


class SavedGraphCreate(_Body):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    graph: dict[str, Any] = Field(
        description="Component graph document in aberration.graph/1 format."
    )
    layout: dict[str, Any] = Field(
        default_factory=dict,
        description="Optional canvas node positions keyed by node or input id.",
    )


class SavedGraphUpdate(_Body):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    graph: dict[str, Any] | None = None
    layout: dict[str, Any] | None = None


class SavedGraphSummary(BaseModel):
    id: str
    name: str
    description: str
    version: int
    node_count: int
    created_at: datetime
    updated_at: datetime


class SavedGraphView(SavedGraphSummary):
    graph: dict[str, Any]
    layout: dict[str, Any]


class HostModelStatus(BaseModel):
    id: str
    family: str
    label: str
    task: Literal["forecast", "score_window"] = "forecast"
    device: Literal["cpu", "cuda"] = "cpu"
    multivariate: bool = False
    parameters: int | None = None
    download_bytes: int = 0
    status: Literal["not_downloaded", "downloading", "ready", "failed"]
    progress: float | None = None
    error: str | None = None


class HostBuiltinComponentView(BaseModel):
    component: str
    name: str
    version: str
    digest: str
    runtime: str
    card: dict[str, Any]


class HostModelsView(BaseModel):
    configured: bool
    available: bool
    error: str | None = None
    components: list[HostBuiltinComponentView]
    models: list[HostModelStatus]


class HostModelDownloadRequest(_Body):
    model: str = Field(min_length=1, max_length=200)


class ReviewRequest(_Body):
    target: Target = Field(
        description="`shadow` for monitors that alert nobody, `live` for those that do."
    )
    note: str | None = Field(
        default=None, max_length=2000, description="Why it is ready, for the reviewer."
    )


class ReviewDecision(_Body):
    decision: Literal["approve", "decline"]
    note: str | None = Field(default=None, max_length=2000)


class PromotionView(BaseModel):
    id: int
    component_id: str
    from_stage: Stage
    to_stage: Stage
    target: Target | None
    level: Literal["replay", "ask", "reviewer", "automatic"]
    state: Literal["waiting", "approved", "declined"]
    requested_by: str
    decided_by: str | None
    replay_id: str | None
    note: str | None
    created_at: datetime
    decided_at: datetime | None


class LibraryComponentView(LibraryComponentSummary):
    source: str
    card: dict[str, Any] | None = Field(
        description="As the component describes itself: ports, settings and role."
    )
    build_log: str | None
    build_seconds: float | None
    conversation_id: str | None
    diff: str | None = Field(description="The source's diff to the version before.")
    versions: list[VersionRef] = Field(description="Every version of this name.")
    replays: list[ReplayRef] = Field(description="Newest first.")
    promotions: list[PromotionView] = Field(description="Oldest first.")
    reviewed_for: list[Target] = Field(
        description="The targets a review approved it for; `stage` is reviewed "
        "once one did."
    )


class BuildView(BaseModel):
    id: str
    build_state: Literal["built", "failed"]
    build_log: str | None = Field(
        description="The compiler's messages, or why the source was refused."
    )
    build_seconds: float | None
    card: dict[str, Any] | None
    wasm_digest: str | None


class ComponentTemplate(BaseModel):
    source: str = Field(description="A `src/lib.rs` to start a draft from.")
    wit: str = Field(description="The contract every component meets, in WIT.")
    guide: str = Field(description="How to write one, and the rules the host enforces.")


class PolicyRule(_Body):
    target: Target
    role: ComponentRole | None = Field(
        default=None, description="Any role if left out."
    )
    agent_id: int | None = Field(default=None, description="Any agent key if left out.")
    level: Level


class PolicyView(BaseModel):
    default: Level = Field(description="The level when no rule matches.")
    rules: list[PolicyRule]


class PolicyUpdate(_Body):
    rules: list[PolicyRule] = Field(max_length=200)
