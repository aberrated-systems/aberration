"""One protocol for comparing terminal alarms on recorded and live data."""

from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .devices import FeatureAttribution


class AlarmPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_gap_ms: int = Field(
        default=60_000,
        ge=1,
        le=86_400_000,
        description="Longest interval between scored ticks to count as evaluated.",
    )
    warmup_ticks: int = Field(
        default=0,
        ge=0,
        le=2**31 - 1,
        description="Exclude the first N executed ticks since the run began.",
    )


class MonitorAlarmQuery(AlarmPolicy):
    start: AwareDatetime | None = Field(
        default=None, description="Inclusive observation time."
    )
    end: AwareDatetime | None = Field(
        default=None, description="Inclusive observation time."
    )
    limit: int = Field(
        default=10_000,
        ge=1,
        le=200_000,
        description="Review this many newest observations, including quiet ones.",
    )

    @model_validator(mode="after")
    def ordered(self) -> "MonitorAlarmQuery":
        if self.start is not None and self.end is not None and self.start > self.end:
            raise ValueError("start must be no later than end.")
        return self


class AlarmEpisode(BaseModel):
    start: datetime
    end: datetime
    results: int = Field(
        description="Consecutive firing ticks, once per tick across all output ports."
    )
    muted: bool = Field(description="Every firing in this episode was muted.")
    muted_ticks: int
    score: float | None
    threshold: float | None
    attributions: list[FeatureAttribution] = Field(default_factory=list)


Exclusion = Literal["warmup", "unavailable", "unknown"]
GapReason = Literal[Exclusion, "sequence_gap", "time_gap"]


class AlarmGap(BaseModel):
    start: datetime
    end: datetime
    reasons: list[GapReason]


class ExcludedFiring(BaseModel):
    time: datetime
    reason: Exclusion
    muted: bool


class AlarmReview(BaseModel):
    """Only consecutive eligible observations inside the gap limit add time."""

    policy: AlarmPolicy
    start: datetime | None
    end: datetime | None
    ticks: int
    evaluated_ticks: int
    warmup_ticks: int
    unavailable_ticks: int
    unknown_ticks: int
    evaluated_seconds: float
    gap_seconds: float
    gap_count: int
    gaps: list[AlarmGap] = Field(
        description="Latest 20 intervals excluded from evaluated time."
    )
    firing_ticks: int
    muted_ticks: int
    excluded_firing_ticks: int
    excluded_muted_ticks: int
    excluded: list[ExcludedFiring] = Field(
        description="Latest 20 firing ticks outside the review, oldest first."
    )
    count: int = Field(
        description="Alarm episodes on evaluated ticks, including muted episodes."
    )
    listed: list[AlarmEpisode] = Field(description="Latest 20 episodes, oldest first.")
    episodes_per_day: float | None
    false_alarms_per_day: float | None = Field(
        description="Unknown without verified normal intervals."
    )


class MonitorAlarmReview(AlarmReview):
    monitor_id: str
    shadow: bool
    running_since: datetime | None
    complete: bool = Field(
        description="True if all retained rows in the selected window fit."
    )


class EvidenceWindowQuery(AlarmPolicy):
    start: AwareDatetime
    end: AwareDatetime
    limit: int = Field(default=50, ge=1, le=200)

    @model_validator(mode="after")
    def ordered(self) -> "EvidenceWindowQuery":
        if self.start > self.end:
            raise ValueError("start must be no later than end.")
        return self


class EvidenceTick(BaseModel):
    timestamp: datetime
    created: datetime | None
    sequence_number: int
    input_timestamps: dict[str, datetime]
    evaluated: bool
    scorable: bool | None
    alarm: bool
    muted: bool
    anomaly_score: float | None
    threshold: float


class MonitorEvidenceWindow(BaseModel):
    requested_start: datetime
    requested_end: datetime
    requested_seconds: float
    scored_fraction: float | None = Field(
        description="Evaluated share in milliseconds. Null at zero duration."
    )
    review: MonitorAlarmReview
    ticks: list[EvidenceTick]
