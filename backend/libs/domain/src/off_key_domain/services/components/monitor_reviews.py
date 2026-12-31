"""Review one tested graph against a baseline and a matching shadow activation."""

from contextlib import aclosing
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from off_key_core.auth.permissions import Permission
from off_key_core.db.models import (
    Agent,
    GraphRun,
    GraphRunSnapshot,
    MonitorReview,
    User,
)
from off_key_core.models.pipeline_digest import digest
from off_key_core.schemas.alarm_review import MonitorAlarmQuery, MonitorAlarmReview
from off_key_core.schemas.components import (
    ComponentGraphExecutionConfig,
    GraphRecordingQuery,
)
from off_key_core.schemas.monitor_reviews import (
    BlindMonitorReview,
    MonitorDecision,
    MonitorRecommendation,
    MonitorReviewCreate,
    MonitorReviewEvidence,
    MonitorReviewView,
    Recommendation,
    RecordedCase,
    RecordedDecision,
    RecordedRecommendation,
    ReviewAuthor,
    ReviewedRun,
    ShadowObservation,
)
from off_key_core.schemas.pipelines import MonitorDetail
from pydantic import ValidationError as SchemaError

from ...errors import ConflictError, ForbiddenError, NotFoundError, ValidationError
from ..alarm_review import review_monitor
from ..data import CatalogueDataService
from ..dojo.labels import dataset_row, dataset_series, labels_hidden
from ..orchestration.radar import RadarOrchestrationService
from .graph_runs import PAGE_BYTES, GraphRunAccess, observed_values, read_recording
from .library import ComponentLibrary


def _author(caller: Agent | User) -> ReviewAuthor:
    if isinstance(caller, Agent):
        return ReviewAuthor(kind="agent", id=caller.id, name=caller.name)
    return ReviewAuthor(kind="member", id=caller.id, name=caller.email)


def _summary(run: GraphRun) -> ReviewedRun:
    alarms = run.result["alarms"]
    return ReviewedRun(
        run_id=run.id,
        graph_digest="sha256:" + digest(run.graph),
        runtime_revision=run.runtime_revision,
        passed=run.result["passed"],
        truncated=run.result["coverage"]["truncated"],
        evaluated_seconds=alarms["evaluated_seconds"],
        episodes=alarms["count"],
        episodes_per_day=alarms["episodes_per_day"],
    )


def _view(row: MonitorReview) -> MonitorReviewView:
    permissions = [Permission.manage_monitors]
    if row.evidence["dataset_id"] is not None:
        permissions.append(Permission.use_dojo)
    return MonitorReviewView(
        **row.evidence,
        decision_member_permissions=permissions,
        id=row.id,
        revision=len(row.recommendations) + int(row.decision is not None),
        recommendations=row.recommendations,
        decision=row.decision,
    )


def _recommendation(
    caller: Agent | User, request: Recommendation, evidence: MonitorReviewEvidence
) -> RecordedRecommendation:
    if request.action == "request_approval":
        for run in (evidence.selected, evidence.baseline):
            if not run.passed or not run.evaluated_seconds:
                raise ValidationError(
                    "Both runs must finish and score time before approval."
                )
        if not evidence.shadow.complete or not evidence.shadow.evaluated_seconds:
            raise ValidationError(
                "Choose a shadow window that fits and includes scored time."
            )
        if not evidence.cases:
            raise ValidationError(
                "Cite at least one observation before requesting approval."
            )
    return RecordedRecommendation(
        action=request.action,
        note=request.note,
        author=_author(caller),
        blind=isinstance(caller, Agent) and caller.blind_review is not None,
        created_at=datetime.now(UTC),
    )


def _responded(access: GraphRunAccess, review: MonitorReviewView) -> bool:
    return any(
        entry.blind
        and entry.author.kind == "agent"
        and entry.author.id == access.caller.id
        for entry in review.recommendations
    )


def _version_digest(
    graph: dict[str, Any],
    bindings: dict[str, list[str]],
    max_stale_ms: int | None,
    fuel: int,
) -> str:
    return "sha256:" + digest(
        {
            "graph": graph,
            "bindings": bindings,
            "max_stale_ms": max_stale_ms,
            "fuel": fuel,
        }
    )


def _match_shadow(monitor: MonitorDetail, version_digest: str) -> None:
    if not monitor.shadow:
        raise ValidationError("Choose a shadow monitor.")
    try:
        config = ComponentGraphExecutionConfig.model_validate(
            monitor.configuration.get("component_graph")
        )
    except SchemaError as exc:
        raise ValidationError(
            "Choose a monitor with a pinned component graph."
        ) from exc
    readings = {item.input_key: item.reading_id for item in config.bindings}
    lanes = {
        name: [readings[key] for key in keys]
        for name, keys in config.input_lanes.items()
    }
    if (
        len(readings) != len(config.bindings)
        or set(monitor.stream_ids) != set(readings.values())
        or config.held_seconds
        or _version_digest(config.graph, lanes, config.max_stale_ms, config.fuel)
        != version_digest
    ):
        raise ValidationError(
            "Match the shadow graph, ordered readings, hold policy and fuel "
            "to the selected run."
        )


async def _capture_shadow(
    data: CatalogueDataService,
    monitor: MonitorDetail,
    request: MonitorReviewCreate,
    run: GraphRun,
) -> tuple[MonitorAlarmReview, dict[int, ShadowObservation]]:
    query = MonitorAlarmQuery(
        **run.result["alarms"]["policy"],
        start=request.shadow_start,
        end=request.shadow_end,
        limit=200_000,
    )
    wanted = {case.time_ms for case in request.cases if case.source == "shadow"}
    observed: dict[int, ShadowObservation] = {}

    async def observations():
        stream = data.alarm_observations(
            stream_ids=monitor.stream_ids,
            service_id=monitor.id,
            start=query.start,
            end=query.end,
            limit=query.limit,
        )
        try:
            async for row in stream:
                if row["newest_rank"] <= query.limit:
                    if row["strategy"] != "component_graph" or row["alarm"]:
                        raise ValidationError(
                            "The window contains decisions outside shadow mode."
                        )
                    time_ms = round(row["timestamp"].timestamp() * 1000)
                    if time_ms in wanted:
                        if time_ms in observed:
                            raise ValidationError(
                                "Choose a millisecond with a single shadow observation."
                            )
                        observed[time_ms] = ShadowObservation.model_validate(row)
                yield row
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()

    async with aclosing(observations()) as stream:
        review = await review_monitor(monitor, query, stream)
    if observed.keys() != wanted:
        raise ValidationError("A cited shadow observation is missing from this window.")
    return review, observed


class MonitorReviews:
    def __init__(self, library: ComponentLibrary):
        self.library = library
        self.session = library.session

    async def _check_dataset_labels(
        self, access: GraphRunAccess, dataset_id: str | None, *, lock: bool = False
    ) -> None:
        if dataset_id is None:
            return
        dataset = await dataset_row(self.session, dataset_id, lock=lock)
        if labels_hidden(dataset, access.caller):
            raise ForbiddenError(
                "Reviews of datasets with hidden labels are for members only."
            )

    async def _runs(
        self,
        access: GraphRunAccess,
        selected_id: str,
        baseline_id: str,
    ) -> tuple[GraphRun, GraphRun, GraphRunSnapshot]:
        selected, snapshot = await self.library.require_graph_run(access, selected_id)
        baseline, other = await self.library.require_graph_run(access, baseline_id)
        if snapshot.id != other.id:
            raise ValidationError(
                "Replay the baseline on the selected run's frozen inputs."
            )
        await self._check_dataset_labels(access, snapshot.dataset_id)
        return selected, baseline, snapshot

    async def _readings(
        self, snapshot: GraphRunSnapshot, run: GraphRun
    ) -> dict[str, list[str]]:
        if not snapshot.bindings or run.result["manifest"]["source"] == "inline":
            raise ValidationError(
                "Replay readings with known IDs to compare with a shadow monitor."
            )
        if snapshot.dataset_id is None:
            return snapshot.bindings
        series = await dataset_series(self.session, snapshot.dataset_id)

        def resolve(ref: str) -> str:
            matches = [s for s in series if ref in (s.id, s.name, s.reading_id)]
            if len(matches) != 1 or not matches[0].reading_id:
                raise ValidationError(
                    f"Dataset series {ref!r} must identify one recorded reading."
                )
            return matches[0].reading_id

        return {
            name: [resolve(ref) for ref in refs]
            for name, refs in snapshot.bindings.items()
        }

    async def _cases(
        self,
        request: MonitorReviewCreate,
        selected: GraphRun,
        baseline: GraphRun,
        observed: dict[int, ShadowObservation],
    ) -> list[RecordedCase]:
        cases = []
        remaining = PAGE_BYTES
        for case in request.cases:
            values = observation = None
            if case.source == "shadow":
                observation = observed[case.time_ms]
            else:
                page = await read_recording(
                    self.session,
                    selected if case.source == "selected" else baseline,
                    GraphRecordingQuery(
                        start_ms=case.time_ms,
                        end_ms=case.time_ms,
                        ports=case.ports,
                        limit=1,
                    ),
                )
                if not page.ticks:
                    raise ValidationError(
                        "A cited tick is missing from the replay recording."
                    )
                values = page.ticks[0].ports
            record = RecordedCase(
                **case.model_dump(), values=values, observation=observation
            )
            remaining -= len(record.model_dump_json().encode())
            if remaining < 0:
                raise ValidationError(
                    "The cited evidence is too large. Select fewer cases or ports."
                )
            cases.append(record)
        return cases

    async def create(
        self,
        access: GraphRunAccess,
        request: MonitorReviewCreate,
        monitors: RadarOrchestrationService,
        data: CatalogueDataService,
    ) -> MonitorReviewView:
        selected, baseline, snapshot = await self._runs(
            access, request.selected_run_id, request.baseline_run_id
        )
        bindings = await self._readings(snapshot, selected)
        version = _version_digest(
            graph=selected.graph,
            bindings=bindings,
            max_stale_ms=snapshot.max_stale_ms,
            fuel=selected.fuel,
        )
        detail = await monitors.get_radar_service(request.shadow_monitor_id)
        if not detail or detail["id"] != request.shadow_monitor_id:
            raise NotFoundError("Shadow monitor not found.")
        monitor = MonitorDetail.model_validate(detail)
        _match_shadow(monitor, version)
        shadow, observed = await _capture_shadow(data, monitor, request, selected)
        evidence = MonitorReviewEvidence(
            objective=request.objective,
            constraints=request.constraints,
            protocol=request.protocol,
            version_digest=version,
            dataset_id=snapshot.dataset_id,
            inputs_digest=snapshot.inputs_digest,
            bindings=bindings,
            max_stale_ms=snapshot.max_stale_ms,
            fuel=selected.fuel,
            selected=_summary(selected),
            baseline=_summary(baseline),
            shadow_start=request.shadow_start,
            shadow_end=request.shadow_end,
            shadow=shadow,
            cases=await self._cases(request, selected, baseline, observed),
        )
        first = _recommendation(access.caller, request.recommendation, evidence)
        await self._check_dataset_labels(access, snapshot.dataset_id, lock=True)
        row = MonitorReview(
            id=str(uuid4()),
            selected_run_id=selected.id,
            baseline_run_id=baseline.id,
            shadow_monitor_id=monitor.id,
            evidence=evidence.model_dump(mode="json"),
            recommendations=[first.model_dump(mode="json")],
            decision=None,
        )
        self.session.add(row)
        await self.session.flush()
        return _view(row)

    async def _load(
        self, access: GraphRunAccess, review_id: str, *, lock: bool = False
    ) -> MonitorReview:
        row = await self.session.get(
            MonitorReview, review_id, with_for_update=lock, populate_existing=True
        )
        if row is None:
            raise NotFoundError("Monitor review not found.")
        try:
            await self._runs(access, row.selected_run_id, row.baseline_run_id)
        except NotFoundError:
            raise NotFoundError("Monitor review not found.") from None
        return row

    async def get(
        self, access: GraphRunAccess, review_id: str
    ) -> MonitorReviewView | BlindMonitorReview:
        row = await self._load(access, review_id)
        review = _view(row)
        brief = access.blind_review
        if brief is None or _responded(access, review):
            return review
        return BlindMonitorReview.model_validate(
            row.evidence
            | {
                "objective": brief["objective"],
                "constraints": brief["constraints"],
                "id": row.id,
                "revision": review.revision,
                "cases": [
                    case | {"values": observed_values(case["values"])}
                    for case in row.evidence["cases"]
                ],
            }
        )

    async def update(
        self,
        access: GraphRunAccess,
        review_id: str,
        request: MonitorRecommendation | MonitorDecision,
    ) -> MonitorReviewView:
        if isinstance(request, MonitorDecision) and not isinstance(access.caller, User):
            raise ForbiddenError("Only a member can decide a monitor review.")
        row = await self._load(access, review_id, lock=True)
        review = _view(row)
        if review.decision is not None:
            raise ConflictError("This review is closed.")
        if review.revision != request.expected_revision:
            raise ConflictError("The review changed. Read the latest revision first.")
        if isinstance(request, MonitorDecision):
            if request.version_digest != review.version_digest:
                raise ConflictError("Use the tested version digest from this review.")
            latest = review.recommendations[-1]
            if request.outcome == "approve" and latest.action != "request_approval":
                raise ConflictError("The latest recommendation must request approval.")
            if (
                latest.action == "request_approval"
                and latest.author.kind == "member"
                and latest.author.id == access.caller.id
            ):
                raise ValidationError("Ask another member to decide your request.")
            row.decision = RecordedDecision(
                **request.model_dump(),
                author=_author(access.caller),
                created_at=datetime.now(UTC),
            ).model_dump(mode="json")
        else:
            if access.blind_review is not None and _responded(access, review):
                raise ConflictError("This key has already recorded its recommendation.")
            if len(review.recommendations) >= 20:
                raise ConflictError(
                    "This review has 20 recommendations. Open a new review."
                )
            recommendation = _recommendation(access.caller, request, review)
            row.recommendations = [
                *row.recommendations,
                recommendation.model_dump(mode="json"),
            ]
        await self.session.flush()
        return _view(row)
