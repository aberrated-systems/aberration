"""Count terminal decisions and measured time in one pass over ordered evidence."""

from collections import Counter, deque
from collections.abc import AsyncIterable, Mapping
from datetime import UTC, datetime
from typing import Any

from off_key_core.schemas.alarm_review import (
    AlarmEpisode,
    AlarmGap,
    AlarmPolicy,
    AlarmReview,
    EvidenceTick,
    ExcludedFiring,
    Exclusion,
    GapReason,
    MonitorAlarmQuery,
    MonitorAlarmReview,
)
from off_key_core.schemas.devices import FeatureAttribution
from off_key_core.schemas.pipelines import MonitorDetail
from off_key_core.utils.timestamps import as_utc


def _at(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)


def per_day(count: int, evaluated_seconds: float) -> float | None:
    if evaluated_seconds == 0:
        return None
    return round(count * 86400 / evaluated_seconds, 3)


class AlarmReviewer:
    """A tick is a decision, regardless of how many output lanes fired."""

    def __init__(self, policy: AlarmPolicy):
        self.policy = policy
        self.ticks = self.firings = self.muted = 0
        self.excluded_firings = self.excluded_muted = 0
        self.episodes = self.gap_count = 0
        self.evaluated_ms = self.gap_ms = 0
        self.first: int | None = None
        self.first_at: datetime | None = None
        self.previous: int | None = None
        self.last_at: datetime | None = None
        self.previous_sequence: int | None = None
        self.previous_exclusion: Exclusion | None = None
        self.exclusions: Counter[Exclusion] = Counter()
        self.listed: deque[AlarmEpisode] = deque(maxlen=20)
        self.excluded: deque[ExcludedFiring] = deque(maxlen=20)
        self.gaps: deque[AlarmGap] = deque(maxlen=20)
        self.firing = False

    def _interval(self, time: int, sequence: int, exclusion: Exclusion | None) -> None:
        if self.previous is None or self.previous_sequence is None:
            self.first = time
            return
        elapsed = time - self.previous
        if elapsed < 0:
            raise ValueError("Alarm observations must be ordered by event time.")
        reasons: set[GapReason] = {e for e in (self.previous_exclusion, exclusion) if e}
        if sequence != self.previous_sequence + 1:
            reasons.add("sequence_gap")
        if elapsed > self.policy.max_gap_ms:
            reasons.add("time_gap")
        if not reasons:
            self.evaluated_ms += elapsed
            return

        self.firing = False
        self.gap_ms += elapsed
        if (
            self.previous_exclusion
            and self.gaps
            and self.gaps[-1].end == _at(self.previous)
        ):
            gap = self.gaps[-1]
            gap.end = _at(time)
            gap.reasons = sorted(reasons.union(gap.reasons))
        else:
            self.gap_count += 1
            self.gaps.append(
                AlarmGap(
                    start=_at(self.previous), end=_at(time), reasons=sorted(reasons)
                )
            )

    def add(
        self,
        *,
        time: int,
        sequence: int,
        scorable: bool | None,
        fired: bool,
        muted: bool = False,
        score: float | None = None,
        threshold: float | None = None,
        attributions: list[dict[str, Any]] | None = None,
        at: datetime | None = None,
    ) -> bool:
        """Return eligibility for label scoring under this same review policy."""
        exclusion: Exclusion | None = None
        if sequence <= self.policy.warmup_ticks:
            exclusion = "warmup"
        elif scorable is None:
            exclusion = "unknown"
        elif not scorable:
            exclusion = "unavailable"
        self._interval(time, sequence, exclusion)
        observed_at = as_utc(at) if at is not None else _at(time)
        if self.first_at is None:
            self.first_at = observed_at
        self.last_at = observed_at
        self.ticks += 1
        self.previous = time
        self.previous_sequence = sequence
        self.previous_exclusion = exclusion
        if exclusion:
            self.exclusions[exclusion] += 1
            if fired:
                self.excluded_firings += 1
                self.excluded_muted += int(muted)
                self.excluded.append(
                    ExcludedFiring(time=_at(time), reason=exclusion, muted=muted)
                )
            return False
        if not fired:
            self.firing = False
            return True

        self.firings += 1
        self.muted += int(muted)
        if not self.firing:
            self.episodes += 1
            self.listed.append(
                AlarmEpisode(
                    start=_at(time),
                    end=_at(time),
                    results=0,
                    score=None,
                    threshold=None,
                    muted=True,
                    muted_ticks=0,
                )
            )
        episode = self.listed[-1]
        episode.end = _at(time)
        episode.results += 1
        episode.muted &= muted
        episode.muted_ticks += int(muted)
        if episode.results == 1 or (
            score is not None and (episode.score is None or score > episode.score)
        ):
            episode.score = score
            episode.threshold = threshold
            episode.attributions = [
                FeatureAttribution.model_validate(item)
                for item in (attributions or [])[:5]
            ]
        self.firing = True
        return True

    def result(self) -> AlarmReview:
        seconds = self.evaluated_ms / 1000
        return AlarmReview(
            policy=self.policy,
            start=self.first_at,
            end=self.last_at,
            ticks=self.ticks,
            evaluated_ticks=self.ticks - self.exclusions.total(),
            warmup_ticks=self.exclusions["warmup"],
            unavailable_ticks=self.exclusions["unavailable"],
            unknown_ticks=self.exclusions["unknown"],
            evaluated_seconds=seconds,
            gap_seconds=self.gap_ms / 1000,
            gap_count=self.gap_count,
            gaps=list(self.gaps),
            firing_ticks=self.firings,
            muted_ticks=self.muted,
            excluded_firing_ticks=self.excluded_firings,
            excluded_muted_ticks=self.excluded_muted,
            excluded=list(self.excluded),
            count=self.episodes,
            listed=list(self.listed),
            episodes_per_day=per_day(self.episodes, seconds),
            false_alarms_per_day=None,
        )


def _attributions(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    detectors = [d for d in row["detector_results"] or [] if d.get("attributions")]
    if not detectors:
        return []
    best = max(
        detectors,
        key=lambda d: d["score"] if d.get("score") is not None else -float("inf"),
    )
    return sorted(
        best["attributions"], key=lambda item: (-item["share"], -item["score"])
    )


def evidence_scorable(strategy: str, recorded: bool | None) -> bool | None:
    """Static and adaptive evidence is written only on an actual inference."""
    return recorded if strategy == "component_graph" else True


def add_evidence(review: AlarmReviewer, row: Mapping[str, Any]) -> bool:
    """Use the monitor's decision and eligibility as recorded at execution time."""
    fired = row["alarm"] or row["muted"]
    return review.add(
        time=round(row["timestamp"].timestamp() * 1000),
        sequence=row["sequence_number"],
        scorable=evidence_scorable(row["strategy"], row["scorable"]),
        fired=fired,
        muted=row["muted"],
        score=row["anomaly_score"],
        threshold=row["threshold"],
        attributions=_attributions(row) if fired else None,
        at=row["timestamp"],
    )


async def review_monitor(
    monitor: MonitorDetail,
    query: MonitorAlarmQuery,
    observations: AsyncIterable[Mapping[str, Any]],
    *,
    ticks: list[EvidenceTick] | None = None,
) -> MonitorAlarmReview:
    policy = AlarmPolicy(max_gap_ms=query.max_gap_ms, warmup_ticks=query.warmup_ticks)
    review = AlarmReviewer(policy)
    complete = True
    async for row in observations:
        if row["newest_rank"] > query.limit:
            complete = False
            continue
        evaluated = add_evidence(review, row)
        if ticks is not None:
            ticks.append(
                EvidenceTick.model_validate(
                    {
                        **row,
                        "evaluated": evaluated,
                        "scorable": evidence_scorable(row["strategy"], row["scorable"]),
                        "input_timestamps": {
                            key: value
                            for key, value in row["input_timestamps"].items()
                            if key in monitor.stream_ids
                        },
                    }
                )
            )
    return MonitorAlarmReview(
        **review.result().model_dump(),
        monitor_id=monitor.id,
        shadow=monitor.shadow,
        running_since=monitor.created_at,
        complete=complete,
    )
