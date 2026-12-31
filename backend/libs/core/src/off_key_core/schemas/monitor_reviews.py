"""A frozen monitor comparison and the actions people and agents recommend."""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from ..auth.permissions import Permission
from .alarm_review import MonitorAlarmReview
from .conversations import Identifier

Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=1000),
    Field(description="Use 1 to 1000 characters."),
]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReviewCase(_Body):
    source: Literal["selected", "baseline", "shadow"]
    stance: Literal["for", "against"]
    time_ms: int = Field(ge=-(2**63), le=2**63 - 1)
    ports: list[Identifier] | None = Field(
        default=None,
        min_length=1,
        max_length=4,
        description="Choose 1 to 4 ports for a replay. Omit for shadow.",
    )
    finding: Text

    @model_validator(mode="after")
    def check_ports(self) -> "ReviewCase":
        if (self.source == "shadow") != (self.ports is None):
            raise ValueError("Select ports for replay cases only.")
        return self


class Recommendation(_Body):
    action: Literal["request_data", "propose_revision", "request_approval"]
    note: Text


class BlindReview(_Body):
    """The member's brief for one independent assessment."""

    review_id: Identifier
    objective: Text
    constraints: list[Text] = Field(max_length=8)


class MonitorReviewCreate(_Body):
    objective: Text
    constraints: list[Text] = Field(
        max_length=8, description="Up to 8 constraints, each at most 1000 characters."
    )
    protocol: Text
    selected_run_id: Identifier
    baseline_run_id: Identifier
    shadow_monitor_id: Identifier
    shadow_start: AwareDatetime
    shadow_end: AwareDatetime
    cases: list[ReviewCase] = Field(max_length=12, description="Up to 12 cases.")
    recommendation: Recommendation

    @model_validator(mode="after")
    def check_selection(self) -> "MonitorReviewCreate":
        if self.selected_run_id == self.baseline_run_id:
            raise ValueError("Choose a separate baseline run.")
        if self.shadow_start >= self.shadow_end:
            raise ValueError("shadow_start must precede shadow_end.")
        return self


class MonitorRecommendation(Recommendation):
    expected_revision: int = Field(ge=1)


class MonitorDecision(_Body):
    expected_revision: int = Field(ge=1)
    version_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    outcome: Literal["approve", "decline"]
    note: Text


class ReviewAuthor(BaseModel):
    kind: Literal["agent", "member"]
    id: int
    name: str


class RecordedRecommendation(Recommendation):
    author: ReviewAuthor
    created_at: datetime
    blind: bool = Field(
        default=False,
        description="Recorded with an independent reviewer key before disclosure.",
    )


class RecordedDecision(MonitorDecision):
    author: ReviewAuthor
    created_at: datetime


class ShadowObservation(BaseModel):
    timestamp: datetime
    sequence_number: int
    scorable: bool | None
    alarm: bool
    muted: bool
    anomaly_score: float | None
    threshold: float


class RecordedCase(ReviewCase):
    values: dict[str, Any] | None
    observation: ShadowObservation | None


class ReviewedRun(BaseModel):
    run_id: str
    graph_digest: str
    runtime_revision: str
    passed: bool
    truncated: bool
    evaluated_seconds: float
    episodes: int
    episodes_per_day: float | None


class _Comparison(BaseModel):
    objective: str
    constraints: list[str]
    version_digest: str = Field(
        description="Digest of graph, ordered readings, hold policy and fuel."
    )
    dataset_id: str | None
    inputs_digest: str
    bindings: dict[str, list[str]]
    max_stale_ms: int | None
    fuel: int
    selected: ReviewedRun
    baseline: ReviewedRun
    shadow_start: datetime
    shadow_end: datetime
    shadow: MonitorAlarmReview


class CitedObservation(BaseModel):
    source: Literal["selected", "baseline", "shadow"]
    time_ms: int
    ports: list[str] | None
    values: dict[str, Any] | None
    observation: ShadowObservation | None


class BlindMonitorReview(_Comparison):
    """The member's brief and observations, without any conclusions."""

    id: str
    revision: int
    cases: list[CitedObservation]


class MonitorReviewEvidence(_Comparison):
    protocol: str
    cases: list[RecordedCase]


class MonitorReviewView(MonitorReviewEvidence):
    id: str
    revision: int
    decision_member_permissions: list[Permission] = Field(
        description="Permissions needed to decide another caller's request."
    )
    recommendations: list[RecordedRecommendation]
    decision: RecordedDecision | None
