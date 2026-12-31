"""The living library: write a draft, build it, replay it, ask for review.

A version is content-addressed and never changes once written; a change is a
new version. Agent keys see their own drafts and every version past draft;
members see everything. A passing replay on recorded readings moves a draft
to tested on its own, because the replay is the evidence. Whether a tested
version is reviewed is decided by the promotion policy, and every move is
recorded.
"""

import difflib
import json
import math
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import chain
from typing import Any
from uuid import uuid4

from off_key_core.components import (
    HOST_BUILTINS,
    graph_uses_remote_models,
    handle_host_call,
)
from off_key_core.components.artifacts import artifact_digest, released_artifact
from off_key_core.config.components import get_component_settings
from off_key_core.db.models import (
    Agent,
    ComponentPolicyRule,
    ComponentPromotion,
    ComponentReplay,
    DesignConversation,
    GraphRun,
    GraphRunSnapshot,
    LibraryComponent,
    Telemetry,
    User,
)
from off_key_core.schemas.alarm_review import AlarmPolicy
from off_key_core.schemas.component_graph import (
    GraphDocument,
    check_bindings,
    input_widths,
)
from off_key_core.schemas.components import (
    BuildView,
    ComponentDraft,
    ComponentTemplate,
    GraphRecordingPage,
    GraphRecordingQuery,
    GraphReplayCreate,
    GraphReplayView,
    GraphRunComparison,
    GraphRunReplay,
    GraphRunView,
    GraphValidationRequest,
    GraphValidationView,
    LibraryComponentSummary,
    LibraryComponentView,
    PolicyRule,
    PolicyUpdate,
    PolicyView,
    PromotionView,
    ReplayCreate,
    ReplayRef,
    ReplayView,
    ReviewDecision,
    ReviewRequest,
    VersionRef,
)
from off_key_core.utils.forecast_client import inference_router
from pydantic import TypeAdapter
from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from ...errors import ConflictError, NotFoundError, ValidationError
from ..alarm_review import per_day
from . import graph_runs
from .experiments import replay_manifest
from .graph_inputs import GraphInputs, dataset_series, history_query, load_graph_inputs
from .graph_validation import GraphArtifacts, check_graph
from .monitors import (
    ensure_remote_models,
    required_artifacts,
    resolve_inference_urls,
)
from .replays import (
    PORT_NAME,
    failure,
    graph_failure,
    readings_csv,
    summarize,
    summarize_graph,
    valid_graph_lines,
)
from .reviewer import ComponentReviewer, ComponentReviewRequest
from .sandbox import Sandbox, get_sandbox
from .source_check import problems

_GRAPH = TypeAdapter(GraphDocument)
FUEL = 10_000_000

DEFAULT_LEVEL = "ask"
NUMERIC_INPUTS = {"value", "features", "score", "p-value"}
LISTED = 200
GUIDE = """\
A component is one `src/lib.rs`: a type that implements `Component` (its \
state), `card()`, `init` and `step`, and ends with `component!(Type);`. \
`use aberration_guest::prelude::*;` brings in everything. Start from the \
template and keep its shape.

- card(): title, a description of what it does and when it gives nothing, \
role (Transform, Model, Calibrator, Rule, PostProcessing), category, \
`version: env!("CARGO_PKG_VERSION").into()`, input and output ports \
(PortType Value, Features, Score, PValue, Event, Alarm; Shape PerFeature or \
Joint), settings (Integer, Number, Boolean, Choice with min, max, default).
- init(&Settings): read settings with settings.integer("name"), .number, \
.boolean, .choice; they arrive checked against the card.
- step(&mut self, &Tick): input_number(tick, i)? is input i as Option<f64>, \
None when it has no value this tick. Return one Option<PortValue> per output \
port: PortValue::Number(x) for numbers, PortValue::Event(Event { reason, \
strength }) for an event. None means nothing this tick.
- Every number must be finite. A reading that is not finite arrives as None. \
There is no clock, file, network or randomness: tick.time is the only time.
- Each tick has a fuel budget of 10 million instructions and the instance \
16 MiB of memory.
- The server refuses sources that read other files or define macros: no \
include!, include_str!, macro_rules!, out-of-line `mod name;`, crate \
attributes `#![...]` or attributes beyond derive, cfg, test, allow, inline, \
repr and serde.
- Write a unit test under #[cfg(test)]; it is kept with the source.

Then build_component compiles it (about a second) and replay_component runs \
it on recorded values of a reading and reports where it fired and its fuel \
per tick. A replay that runs every tick moves the draft to tested; \
request_component_review hands it to the promotion policy."""


def _now() -> datetime:
    return datetime.now(UTC)


def version_string(version: int) -> str:
    """The version a draft's card carries: the library's number, as semver."""
    return f"0.{version}.0"


def content_id(name: str, source: str) -> str:
    """The id of a version: sha256 of its name and source, which holds its card."""
    canonical = json.dumps(
        {"name": name, "source": source}, sort_keys=True, separators=(",", ":")
    )
    return "sha256:" + sha256(canonical.encode()).hexdigest()


def _author(caller: User | Agent) -> tuple[int | None, int | None, str]:
    if isinstance(caller, Agent):
        return caller.id, None, caller.name
    return None, caller.id, caller.email


def resolve_level(
    rules: list[ComponentPolicyRule],
    role: str | None,
    target: str,
    agent_id: int | None,
) -> str:
    """The level of the most specific rule that matches; an agent key counts
    more than a role. With no rule, a member is asked.

    The agent key is the one that wrote the version, not the one asking, and
    the role is the card's, which `cards` checks against its output ports.
    """
    best: tuple[int, str] | None = None
    for rule in rules:
        if rule.target != target:
            continue
        if rule.role is not None and rule.role != role:
            continue
        if rule.agent_id is not None and rule.agent_id != agent_id:
            continue
        score = (2 if rule.agent_id is not None else 0) + (1 if rule.role else 0)
        if best is None or score > best[0]:
            best = (score, rule.level)
    return best[1] if best else DEFAULT_LEVEL


def visible(caller: User | Agent, row: LibraryComponent) -> bool:
    """Members see every version; a key sees its own drafts and every version
    past draft."""
    if not isinstance(caller, Agent) or row.stage != "draft":
        return True
    return row.agent_id == caller.id


class ComponentLibrary:
    def __init__(
        self,
        session: AsyncSession,
        sandbox: Sandbox | None = None,
        reviewer: ComponentReviewer | None = None,
    ):
        self.session = session
        self.sandbox = sandbox or get_sandbox()
        self.reviewer = reviewer

    def template(self) -> ComponentTemplate:
        root = self.sandbox.settings.COMPONENTS_DIR
        path = root / "template" / "src" / "lib.rs" if root else None
        wit = self.sandbox.wit()
        if path is None or not path.is_file() or wit is None:
            raise NotFoundError("This server has no component template.")
        return ComponentTemplate(source=path.read_text(), wit=wit, guide=GUIDE)

    # Reading

    def _visible(self, caller: User | Agent, row: LibraryComponent) -> bool:
        return visible(caller, row)

    async def _row(self, caller: User | Agent, component_id: str) -> LibraryComponent:
        row = await self.session.get(LibraryComponent, component_id)
        if row is None or not self._visible(caller, row):
            raise NotFoundError(f"No component {component_id}")
        return row

    @staticmethod
    def _summary(row: LibraryComponent) -> dict[str, Any]:
        card = row.card if isinstance(row.card, dict) else {}
        return {
            "id": row.id,
            "name": row.name,
            "version": row.version,
            "stage": row.stage,
            "title": card.get("title"),
            "role": row.role,
            "build_state": row.build_state,
            "written_by": row.written_by,
            "author_name": row.author_name,
            "parent_id": row.parent_id,
            "wasm_digest": row.wasm_digest,
            "created_at": row.created_at,
        }

    async def listed(
        self, caller: User | Agent, name: str | None = None, stage: str | None = None
    ) -> list[LibraryComponentSummary]:
        """Newest first; an agent key sees only its own drafts."""
        query = select(LibraryComponent).order_by(
            LibraryComponent.created_at.desc(), LibraryComponent.id
        )
        if name is not None:
            query = query.where(LibraryComponent.name == name)
        if stage is not None:
            query = query.where(LibraryComponent.stage == stage)
        rows = await self.session.scalars(query.limit(LISTED * 2))
        return [
            LibraryComponentSummary.model_validate(self._summary(row))
            for row in rows
            if self._visible(caller, row)
        ][:LISTED]

    async def read(
        self, caller: User | Agent, component_id: str
    ) -> LibraryComponentView:
        row = await self._row(caller, component_id)
        versions = await self.session.scalars(
            select(LibraryComponent)
            .where(LibraryComponent.name == row.name)
            .order_by(LibraryComponent.version)
        )
        parent = (
            await self.session.get(LibraryComponent, row.parent_id)
            if row.parent_id
            else None
        )
        if parent is not None and not self._visible(caller, parent):
            parent = None
        replays = await self.session.scalars(
            select(ComponentReplay)
            .where(ComponentReplay.component_id == row.id)
            .order_by(ComponentReplay.created_at.desc())
            .limit(20)
        )
        promotions = list(
            await self.session.scalars(
                select(ComponentPromotion)
                .where(ComponentPromotion.component_id == row.id)
                .order_by(ComponentPromotion.id)
            )
        )
        return LibraryComponentView.model_validate(
            self._summary(row)
            | {
                "source": row.source,
                "card": row.card,
                "build_log": row.build_log,
                "build_seconds": row.build_seconds,
                "conversation_id": row.conversation_id,
                "diff": _diff(parent, row),
                "versions": [
                    VersionRef.model_validate(
                        {
                            "id": item.id,
                            "version": item.version,
                            "stage": item.stage,
                            "created_at": item.created_at,
                        }
                    )
                    for item in versions
                    if self._visible(caller, item)
                ],
                "replays": [
                    ReplayRef(
                        id=item.id,
                        ticks=item.ticks,
                        passed=item.passed,
                        fired_count=int(item.summary.get("fired_count", 0)),
                        created_at=item.created_at,
                    )
                    for item in replays
                ],
                "promotions": [_promotion(item) for item in promotions],
                "reviewed_for": sorted(
                    {
                        item.target
                        for item in promotions
                        if item.to_stage == "reviewed"
                        and item.state == "approved"
                        and item.target
                    }
                ),
            }
        )

    # Writing

    async def write(
        self, caller: User | Agent, draft: ComponentDraft
    ) -> tuple[LibraryComponentView, bool]:
        """Add a draft, or find the same one; whether it is new."""
        found = problems(draft.source)
        if found:
            raise ValidationError(
                "The source cannot be built: " + "; ".join(str(p) for p in found)
            )
        component_id = content_id(draft.name, draft.source)
        taken = ConflictError(
            f"The name {draft.name} is taken by another agent's draft; choose another."
        )
        existing = await self.session.get(LibraryComponent, component_id)
        if existing is not None:
            if not self._visible(caller, existing):
                raise taken
            return await self.read(caller, existing.id), False
        latest = await self.session.scalar(
            select(LibraryComponent)
            .where(LibraryComponent.name == draft.name)
            .order_by(LibraryComponent.version.desc())
            .limit(1)
            .with_for_update()
        )
        if latest is not None and not self._visible(caller, latest):
            raise taken
        if latest is not None and draft.parent_id != latest.id:
            raise ConflictError(
                f"{draft.name} already has version {latest.version} ({latest.id}). "
                "Pass it as parent_id to write the next version, or choose a new name."
            )
        if latest is None and draft.parent_id is not None:
            raise ValidationError(
                f"There is no {draft.name} yet, so it has no version to follow."
            )
        conversation = None
        if draft.conversation_id is not None:
            conversation = await self.session.get(
                DesignConversation, draft.conversation_id
            )
            if conversation is None or not _in_conversation(caller, conversation):
                raise ValidationError(f"No conversation {draft.conversation_id}")
        agent_id, member_id, name = _author(caller)
        row = LibraryComponent(
            id=component_id,
            name=draft.name,
            version=latest.version + 1 if latest else 1,
            parent_id=latest.id if latest else None,
            source=draft.source,
            agent_id=agent_id,
            member_id=member_id,
            written_by="agent" if agent_id is not None else "member",
            author_name=name,
            conversation_id=conversation.id if conversation else None,
            stage="draft",
            build_state="unbuilt",
            created_at=_now(),
        )
        try:
            async with self.session.begin_nested():
                self.session.add(row)
        except IntegrityError as error:
            raise ConflictError(
                f"Another version of {draft.name} was written at the same time. "
                "Read the library and write yours as the next version."
            ) from error
        return await self.read(caller, row.id), True

    async def build(self, caller: User | Agent, component_id: str) -> BuildView:
        """Compile a version in the sandbox; a built one is kept as it is."""
        row = await self._row(caller, component_id)
        if row.build_state != "built":
            # The build takes seconds; it holds no database connection meanwhile.
            await self.session.commit()
            built = await self.sandbox.build(row.source, version_string(row.version))
            row.build_state = "built" if built.ok else "failed"
            row.build_log = built.log or None
            row.build_seconds = round(built.seconds, 3)
            if built.ok and built.wasm is not None and built.card is not None:
                row.wasm = built.wasm
                row.wasm_digest = "sha256:" + sha256(built.wasm).hexdigest()
                row.card = built.card
                row.role = built.card.get("role")
            await self.session.flush()
        return BuildView.model_validate(
            {
                "id": row.id,
                "build_state": row.build_state,
                "build_log": row.build_log,
                "build_seconds": row.build_seconds,
                "card": row.card,
                "wasm_digest": row.wasm_digest,
            }
        )

    # Replaying

    async def _values(
        self, reading_id: str, start: datetime, end: datetime, limit: int
    ) -> list[tuple[int, float]]:
        rows = await self.session.execute(
            history_query(reading_id, start, end)
            .order_by(Telemetry.timestamp.desc())
            .limit(limit)
        )
        return [
            (int(timestamp.timestamp() * 1000), float(value))
            for timestamp, value in reversed(rows.all())
            if value is not None and math.isfinite(value)
        ]

    def _bindings(self, card: dict[str, Any], change: ReplayCreate) -> dict[str, str]:
        ports = [port for port in card.get("inputs") or () if isinstance(port, dict)]
        names = [str(port.get("name")) for port in ports]
        for port in ports:
            if not PORT_NAME.match(str(port.get("name"))):
                raise ValidationError(
                    f"Input port {str(port.get('name'))[:60]!r} needs a plain name: "
                    "lowercase letters, digits, - and _."
                )
            if port.get("type") not in NUMERIC_INPUTS:
                raise ValidationError(
                    f"Input {port.get('name')} takes {port.get('type')}. "
                    "Connect a matching output and replay the graph."
                )
        if change.bindings is not None and change.reading_id is not None:
            raise ValidationError("Give reading_id or bindings, not both.")
        if change.bindings is None:
            if change.reading_id is None:
                raise ValidationError("Name the reading to replay with reading_id.")
            if len(names) != 1:
                raise ValidationError(
                    f"The component has {len(names)} inputs ({', '.join(names)}); "
                    "give bindings with a reading for each."
                )
            return {names[0]: change.reading_id}
        if sorted(change.bindings) != sorted(names):
            raise ValidationError(
                f"bindings must name exactly the inputs {', '.join(names)}."
            )
        return dict(change.bindings)

    async def replay(
        self, caller: User | Agent, component_id: str, change: ReplayCreate
    ) -> ReplayView:
        """Build if need be, then replay recorded readings through the version."""
        built = await self.build(caller, component_id)
        if built.build_state != "built":
            raise ValidationError(
                "The component does not build, so it cannot replay:\n"
                + (built.build_log or "")[:4000]
            )
        row = await self._row(caller, component_id)
        card = row.card or {}
        bindings = self._bindings(card, change)
        end = _now()
        start = end - timedelta(days=change.days)
        each = get_component_settings().COMPONENT_REPLAY_TICKS // len(bindings)
        columns: dict[str, list[tuple[int, float]]] = {}
        for port, reading in bindings.items():
            columns[port] = await self._values(reading, start, end, each)
            if not columns[port]:
                raise ValidationError(
                    f"{reading} has no recorded numbers in the last {change.days} days."
                )
        csv, times = readings_csv(
            list(bindings), columns, max_stale_ms=change.max_stale_ms
        )
        assert row.wasm is not None
        await self.session.commit()
        ran = await self.sandbox.replay(row.wasm, csv, change.settings, FUEL)
        failed = failure(ran.failure)
        passed = failed is None and len(ran.lines) == len(times) and bool(times)
        replay = ComponentReplay(
            id=str(uuid4()),
            component_id=row.id,
            bindings=bindings,
            settings=change.settings,
            start=datetime.fromtimestamp(times[0] / 1000, UTC) if times else start,
            end=datetime.fromtimestamp(times[-1] / 1000, UTC) if times else end,
            ticks=len(ran.lines),
            passed=passed,
            failure=failed,
            summary=summarize(card, columns, times, ran.lines, FUEL),
            seconds=round(ran.seconds, 3),
            requested_by=_author(caller)[2],
            created_at=_now(),
        )
        self.session.add(replay)
        await self.session.flush()
        if passed and row.stage == "draft":
            await self._promote(
                row,
                "tested",
                ComponentPromotion(
                    component_id=row.id,
                    from_stage="draft",
                    to_stage="tested",
                    level="replay",
                    state="approved",
                    requested_by=replay.requested_by,
                    decided_by="replay",
                    replay_id=replay.id,
                    note=f"Ran all {replay.ticks} ticks without a failure.",
                    created_at=_now(),
                    decided_at=_now(),
                ),
            )
        return _replay(replay)

    async def _promote(
        self, row: LibraryComponent, stage: str | None, promotion: ComponentPromotion
    ) -> ComponentPromotion | None:
        """Record a promotion and move the stage; None if a same one won a race."""
        try:
            async with self.session.begin_nested():
                self.session.add(promotion)
                if stage is not None:
                    row.stage = stage
        except IntegrityError:
            await self.session.refresh(row)
            return None
        return promotion

    async def replay_view(
        self, caller: User | Agent, component_id: str, replay_id: str
    ) -> ReplayView:
        row = await self._row(caller, component_id)
        replay = await self.session.get(ComponentReplay, replay_id)
        if replay is None or replay.component_id != row.id:
            raise NotFoundError(f"No replay {replay_id} of {component_id}")
        return _replay(replay)

    async def _resolve_graph_artifacts(
        self, caller: User | Agent, graph: GraphDocument
    ) -> GraphArtifacts:
        needed = required_artifacts(dict(graph))
        cards = {name: spec.card for name, spec in HOST_BUILTINS.items()}
        warnings = []
        fallback_dir = get_component_settings().COMPONENT_LIBRARY_DIR
        artifacts: dict[str, bytes] = {}
        component_ids = []
        for name, digest in needed.items():
            local = released_artifact(fallback_dir, name, digest)
            if local is not None:
                artifacts[name] = local
                warnings.append(
                    f"The host checks the version, settings and ports of {name} "
                    "at replay. The release includes no separate card."
                )
                continue
            stmt = select(LibraryComponent).where(
                LibraryComponent.name == name,
                LibraryComponent.wasm_digest == digest,
                LibraryComponent.build_state == "built",
                LibraryComponent.wasm.is_not(None),
            )
            if isinstance(caller, Agent):
                stmt = stmt.where(
                    or_(
                        LibraryComponent.stage != "draft",
                        LibraryComponent.agent_id == caller.id,
                    )
                )
            stmt = stmt.order_by(LibraryComponent.version.desc()).limit(1)
            row = (await self.session.execute(stmt)).scalar_one_or_none()
            if row is None or row.wasm is None or not visible(caller, row):
                raise ValidationError(
                    f"No visible build of {name!r} matches this digest. "
                    "Use the wasm_digest of a built component you can read."
                )
            if artifact_digest(row.wasm) != digest:
                raise ValidationError(f"Component {name!r} digest mismatch.")
            if row.card is None:
                raise ValidationError(f"Component {name!r} has no built card.")
            cards[name] = row.card
            artifacts[name] = row.wasm
            component_ids.append(row.id)
        check_graph(graph, cards)
        return GraphArtifacts(artifacts, component_ids, warnings)

    async def validate_graph(
        self, access: graph_runs.GraphRunAccess, request: GraphValidationRequest
    ) -> GraphValidationView:
        access.check_dataset(request.dataset_id)
        resolved = await self._resolve_graph_artifacts(access.caller, request.graph)
        if request.dataset_id is not None:
            await dataset_series(
                self.session,
                request.dataset_id,
                chain.from_iterable(request.bindings.values()),
            )
        return GraphValidationView(
            input_widths=input_widths(request.graph),
            warnings=resolved.warnings,
            component_eligibility=await graph_runs.component_eligibility(
                self.session, resolved.component_ids
            ),
        )

    async def replay_graph(
        self, access: graph_runs.GraphRunAccess, request: GraphReplayCreate
    ) -> GraphReplayView:
        """Replay a pinned `aberration.graph/1` on history, a dataset, or inline CSV."""
        access.check_dataset(request.dataset_id)
        resolved = await self._resolve_graph_artifacts(access.caller, request.graph)
        max_ticks = get_component_settings().COMPONENT_REPLAY_TICKS
        inputs = await load_graph_inputs(self.session, request, max_ticks, _now())
        if request.dataset_id:
            inputs.validate_dataset(request.graph)
        csv, times = inputs.csv(request.max_stale_ms)
        snapshot = graph_runs.freeze_inputs(
            inputs,
            csv,
            request.dataset_id,
            request.bindings,
            max_ticks,
            request.max_stale_ms,
        )
        return await self._execute_graph(
            access.caller,
            dict(request.graph),
            resolved,
            snapshot,
            inputs,
            csv,
            times,
            alarm_policy=request.alarm_policy,
            include_recording=request.include_recording,
        )

    async def require_graph_run(
        self, access: graph_runs.GraphRunAccess, run_id: str
    ) -> tuple[GraphRun, GraphRunSnapshot]:
        row = (
            await self.session.execute(
                select(GraphRun, GraphRunSnapshot)
                .join(GraphRunSnapshot)
                .where(GraphRun.id == run_id)
            )
        ).one_or_none()
        if row is None:
            raise NotFoundError(f"No graph run {run_id}")
        run, snapshot = row
        access.check_dataset(snapshot.dataset_id)
        caller = access.caller
        if isinstance(caller, Agent) and run.component_ids:
            versions = (
                await self.session.scalars(
                    select(LibraryComponent)
                    .options(
                        load_only(
                            LibraryComponent.id,
                            LibraryComponent.stage,
                            LibraryComponent.agent_id,
                        )
                    )
                    .where(LibraryComponent.id.in_(run.component_ids))
                )
            ).all()
            if len(versions) != len(run.component_ids) or any(
                not visible(caller, version) for version in versions
            ):
                raise NotFoundError(f"No graph run {run_id}")
        return run, snapshot

    async def graph_run(
        self, access: graph_runs.GraphRunAccess, run_id: str
    ) -> GraphRunView:
        run, snapshot = await self.require_graph_run(access, run_id)
        return await graph_runs.run_view(self.session, access.caller, run, snapshot)

    async def compare_graph_runs(
        self, access: graph_runs.GraphRunAccess, run_id: str, baseline_id: str
    ) -> GraphRunComparison:
        selected, snapshot = await self.require_graph_run(access, run_id)
        baseline, other = await self.require_graph_run(access, baseline_id)
        if selected.id == baseline.id or snapshot.id != other.id:
            raise ValidationError(
                "Use replay_graph_run to compare distinct runs on one snapshot."
            )
        return graph_runs.compare_runs(selected, baseline, snapshot)

    async def graph_recording(
        self, access: graph_runs.GraphRunAccess, run_id: str, query: GraphRecordingQuery
    ) -> GraphRecordingPage:
        run, _ = await self.require_graph_run(access, run_id)
        page = await graph_runs.read_recording(self.session, run, query)
        if access.blind_review is not None:
            for tick in page.ticks:
                tick.ports = graph_runs.observed_values(tick.ports)
        return page

    async def replay_graph_run(
        self, access: graph_runs.GraphRunAccess, run_id: str, request: GraphRunReplay
    ) -> GraphReplayView:
        run, snapshot = await self.require_graph_run(access, run_id)
        try:
            original = _GRAPH.validate_python(run.graph)
            if snapshot.bindings is not None:
                check_bindings(original, snapshot.bindings)
        except ValueError as exc:
            raise ValidationError(f"Invalid frozen graph or bindings. {exc}") from exc
        graph = request.graph or original
        if list(input_widths(graph).items()) != list(input_widths(original).items()):
            raise ValidationError(
                "Keep the original graph's input IDs, order and widths."
            )
        resolved = await self._resolve_graph_artifacts(access.caller, graph)
        inputs, csv, times = await graph_runs.thaw_inputs(self.session, snapshot)
        if snapshot.dataset_id:
            inputs.validate_dataset(graph)
        return await self._execute_graph(
            access.caller,
            dict(graph),
            resolved,
            snapshot,
            inputs,
            csv,
            times,
            source_run_id=run.id,
            alarm_policy=AlarmPolicy.model_validate(run.result["alarms"]["policy"]),
        )

    async def _execute_graph(
        self,
        caller: User | Agent,
        graph: dict[str, Any],
        resolved: GraphArtifacts,
        snapshot: GraphRunSnapshot,
        inputs: GraphInputs,
        csv: str,
        times: list[int],
        *,
        alarm_policy: AlarmPolicy,
        source_run_id: str | None = None,
        include_recording: bool = False,
    ) -> GraphReplayView:
        model_revisions: dict[str, str | None] = {}
        host_call_handler = None
        if graph_uses_remote_models(graph):
            primary_url, gpu_url = resolve_inference_urls()
            if not primary_url and not gpu_url:
                raise ValidationError(
                    "This graph uses a host-backed model, but FORECAST_API_URL "
                    "(or GPU_INFERENCE_API_URL) is not configured."
                )
            await ensure_remote_models(
                graph, primary_url, gpu_url=gpu_url, fail_if_pending=True
            )
            client = inference_router(url=primary_url, gpu_url=gpu_url)
            host_call_handler = lambda msg: handle_host_call(  # noqa: E731
                msg, client, observed_revisions=model_revisions
            )
        await self.session.commit()
        ran = await self.sandbox.replay_graph(
            graph,
            resolved.wasm,
            csv,
            FUEL,
            host_call_handler=host_call_handler,
        )
        failed = graph_failure(ran.lines, times, ran.failure)
        lines = valid_graph_lines(ran.lines, times)
        labels = [
            (start_ms, end_ms)
            for start_ms, end_ms in inputs.labels or ()
            if times and start_ms <= times[-1] and end_ms >= times[0]
        ]
        summary = summarize_graph(
            lines,
            labels=labels,
            graph=graph,
            bindings=snapshot.bindings,
            alarm_policy=alarm_policy,
        )
        failed = summary["stopped"] or failed
        ticks = summary["ticks"]
        passed = failed is None and ticks == len(times) and bool(times)
        alarms = (
            summary["alarms"]
            if passed
            else summary["alarms"].model_copy(update={"episodes_per_day": None})
        )
        coverage = inputs.coverage(
            summary, len(times), snapshot.tick_limit, snapshot.max_stale_ms
        )
        recording_ndjson = (
            "\n".join(json.dumps(line, separators=(",", ":")) for line in ran.lines)
            if include_recording and ran.lines
            else None
        )
        result = GraphReplayView.model_validate(
            {
                "run_id": str(uuid4()),
                "ticks": ticks,
                "passed": passed,
                "failure": failed,
                "fired_count": summary["fired_count"],
                "alarms": alarms,
                "fired_per_day": per_day(
                    coverage.scored_firings, alarms.evaluated_seconds
                )
                if passed
                else None,
                "fired": summary["fired"],
                "dataset_id": snapshot.dataset_id,
                "start": datetime.fromtimestamp(times[0] / 1000, UTC),
                "end": datetime.fromtimestamp(times[-1] / 1000, UTC),
                "seconds": round(ran.seconds, 3),
                "coverage": coverage,
                "label_evaluation": summary["label_evaluation"] if passed else None,
                "peak_attributions": summary["peak_attributions"],
                "recording": recording_ndjson,
                "manifest": replay_manifest(
                    graph,
                    snapshot,
                    inputs.inline_times is not None,
                    lines,
                    labels,
                    model_revisions,
                    FUEL,
                ),
            }
        )
        await graph_runs.save_run(
            self.session,
            snapshot,
            result,
            lines,
            source_run_id=source_run_id,
            graph=graph,
            component_ids=resolved.component_ids,
            requested_by=_author(caller)[2],
            agent_id=caller.id if isinstance(caller, Agent) else None,
            fuel=FUEL,
        )
        return await graph_runs.visible_result(self.session, caller, result)

    # Promoting

    async def request_review(
        self, caller: User | Agent, component_id: str, request: ReviewRequest
    ) -> PromotionView:
        """Hand a tested version to the promotion policy for one target."""
        row = await self._row(caller, component_id)
        if row.stage == "draft":
            raise ValidationError(
                "Replay it first: a version is reviewed only after a replay on "
                "recorded readings ran every tick."
            )
        waiting = await self.session.scalar(
            select(ComponentPromotion).where(
                ComponentPromotion.component_id == row.id,
                ComponentPromotion.target == request.target,
                ComponentPromotion.state.in_(("waiting", "approved")),
                ComponentPromotion.to_stage == "reviewed",
            )
        )
        if waiting is not None:
            return _promotion(waiting)
        rules = list(await self.session.scalars(select(ComponentPolicyRule)))
        level = resolve_level(rules, row.role, request.target, row.agent_id)
        tested = await self.session.scalar(
            select(ComponentReplay)
            .where(ComponentReplay.component_id == row.id, ComponentReplay.passed)
            .order_by(ComponentReplay.created_at.desc())
            .limit(1)
        )
        state = "waiting"
        decided_by: str | None = None
        decided_at: datetime | None = None
        note = request.note
        if level == "automatic":
            state = "approved"
            decided_by = "policy: automatic"
            decided_at = _now()
        elif level == "reviewer" and self.reviewer is not None and tested is not None:
            outcome = await self._run_reviewer(caller, row, request.target, tested)
            if outcome.note:
                note = ((note + "\n\n") if note else "") + outcome.note
            if outcome.decision is not None:
                state = "approved" if outcome.decision == "approve" else "declined"
                decided_by = outcome.decided_by
                decided_at = _now()
        elif level == "reviewer":
            note = ((note + "\n\n") if note else "") + (
                "Automated review is unavailable. A member must decide this request."
            )
        promotion = ComponentPromotion(
            component_id=row.id,
            from_stage=row.stage,
            to_stage="reviewed",
            target=request.target,
            level=level,
            state=state,
            requested_by=_author(caller)[2],
            decided_by=decided_by,
            replay_id=tested.id if tested is not None else None,
            note=note,
            created_at=_now(),
            decided_at=decided_at,
        )
        recorded = await self._promote(
            row,
            "reviewed" if state == "approved" and row.stage == "tested" else None,
            promotion,
        )
        if recorded is None:
            return await self.request_review(caller, component_id, request)
        return _promotion(recorded)

    async def _run_reviewer(
        self,
        caller: User | Agent,
        row: LibraryComponent,
        target: str,
        replay: ComponentReplay,
    ):
        assert self.reviewer is not None
        parent = (
            await self.session.get(LibraryComponent, row.parent_id)
            if row.parent_id
            else None
        )
        diff = (
            _diff(parent, row)
            if parent is not None and visible(caller, parent)
            else None
        )
        return await self.reviewer.review(
            ComponentReviewRequest(
                name=row.name,
                version=version_string(row.version),
                role=row.role,
                target=target,
                card=row.card or {},
                source=row.source,
                diff=diff,
                replay_ticks=replay.ticks,
                replay_summary=replay.summary or {},
            )
        )

    async def decide(
        self,
        member: User,
        component_id: str,
        promotion_id: int,
        decision: ReviewDecision,
    ) -> PromotionView:
        """A member approves or declines a waiting review."""
        row = await self._row(member, component_id)
        promotion = await self.session.get(ComponentPromotion, promotion_id)
        if promotion is None or promotion.component_id != row.id:
            raise NotFoundError(f"No review {promotion_id} of {component_id}")
        if promotion.state != "waiting":
            raise ConflictError(f"This review was already {promotion.state}.")
        if promotion.requested_by == _author(member)[2]:
            raise ValidationError(
                "You asked for this review, so another member decides it."
            )
        promotion.state = "approved" if decision.decision == "approve" else "declined"
        promotion.decided_by = _author(member)[2]
        promotion.decided_at = _now()
        if decision.note:
            promotion.note = (
                (promotion.note + "\n\n") if promotion.note else ""
            ) + decision.note
        if promotion.state == "approved" and row.stage == "tested":
            row.stage = "reviewed"
        await self.session.flush()
        return _promotion(promotion)

    async def policy(self) -> PolicyView:
        rules = await self.session.scalars(
            select(ComponentPolicyRule).order_by(ComponentPolicyRule.id)
        )
        return PolicyView(
            default=DEFAULT_LEVEL,
            rules=[
                PolicyRule.model_validate(
                    {
                        "target": rule.target,
                        "role": rule.role,
                        "agent_id": rule.agent_id,
                        "level": rule.level,
                    }
                )
                for rule in rules
            ],
        )

    async def set_policy(self, member: User, update: PolicyUpdate) -> PolicyView:
        """Replace every rule; the most specific match decides a request."""
        keys = [(rule.target, rule.role, rule.agent_id) for rule in update.rules]
        if len(set(keys)) != len(keys):
            raise ValidationError("Two rules name the same target, role and agent key.")
        agents = {rule.agent_id for rule in update.rules if rule.agent_id is not None}
        if agents:
            known = set(
                await self.session.scalars(select(Agent.id).where(Agent.id.in_(agents)))
            )
            if agents - known:
                raise ValidationError(
                    f"No agent key {sorted(agents - known)[0]}; list them under Agents."
                )
        await self.session.execute(delete(ComponentPolicyRule))
        name = _author(member)[2]
        for rule in update.rules:
            self.session.add(
                ComponentPolicyRule(
                    target=rule.target,
                    role=rule.role,
                    agent_id=rule.agent_id,
                    level=rule.level,
                    updated_by=name,
                    updated_at=_now(),
                )
            )
        await self.session.flush()
        return await self.policy()


def _in_conversation(caller: User | Agent, conversation: DesignConversation) -> bool:
    if isinstance(caller, Agent):
        return caller.hosted or conversation.agent_id == caller.id
    return conversation.member_id == caller.id


def _diff(parent: LibraryComponent | None, row: LibraryComponent) -> str | None:
    if parent is None:
        return None
    lines = difflib.unified_diff(
        parent.source.splitlines(keepends=True),
        row.source.splitlines(keepends=True),
        fromfile=f"{parent.name} {version_string(parent.version)}",
        tofile=f"{row.name} {version_string(row.version)}",
    )
    return "".join(lines)[:40_000]


def _promotion(item: ComponentPromotion) -> PromotionView:
    return PromotionView.model_validate(item, from_attributes=True)


def _replay(item: ComponentReplay) -> ReplayView:
    return ReplayView.model_validate(
        {
            "id": item.id,
            "component_id": item.component_id,
            "bindings": item.bindings,
            "settings": item.settings,
            "start": item.start,
            "end": item.end,
            "ticks": item.ticks,
            "passed": item.passed,
            "failure": item.failure,
            "summary": item.summary,
            "seconds": item.seconds,
            "requested_by": item.requested_by,
            "created_at": item.created_at,
        }
    )
