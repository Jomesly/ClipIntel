"""Pure, versioned provisional ranking; scores never approve or acquire media."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import math
from typing import Mapping


DEFAULT_WEIGHTS = {
    'velocity': 0.25, 'freshness': 0.20, 'entertainment': 0.20,
    'hook': 0.10, 'relevance': 0.10, 'context': 0.10, 'suitability': 0.05,
}


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('Timestamp requires a timezone')
    return value.astimezone(timezone.utc)


def _finite(value, *, minimum=0, maximum=None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('Expected a finite number')
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError('Number is outside its allowed range')
    return float(value)


@dataclass(frozen=True)
class FactorResult:
    value: float | None
    reason: str
    evidence_ids: tuple[str, ...] = ()
    evidence_kind: str = 'human'

    def __post_init__(self):
        if self.value is not None:
            _finite(self.value, maximum=100)
        if self.evidence_kind not in ('human', 'local_analysis', 'provider_metadata', 'provider_metric'):
            raise ValueError('Unknown factor evidence kind')


@dataclass(frozen=True)
class MetricObservation:
    views: int
    observed_at: datetime
    observation_id: str

    def __post_init__(self):
        if type(self.views) is not int or self.views < 0:
            raise ValueError('View count must be a nonnegative integer')
        _aware(self.observed_at)
        if not isinstance(self.observation_id, str) or not self.observation_id:
            raise ValueError('An independent observation ID is required')


@dataclass(frozen=True)
class RankingConfig:
    version: str = 'discovery-v1'
    weights: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    velocity_reference_vpm: float = 10
    max_sample_age: timedelta = timedelta(hours=24)

    def __post_init__(self):
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError('Scoring version is required')
        if not self.weights or set(self.weights) - DEFAULT_WEIGHTS.keys():
            raise ValueError('Choose known ranking factors')
        for weight in self.weights.values():
            _finite(weight)
        if math.fsum(self.weights.values()) <= 0:
            raise ValueError('At least one weight must be positive')
        if _finite(self.velocity_reference_vpm) <= 0:
            raise ValueError('Velocity reference must be positive')
        if not isinstance(self.max_sample_age, timedelta) or self.max_sample_age <= timedelta(0):
            raise ValueError('Sample age must be positive')
        # A caller changing its original dict must not revise past configuration.
        object.__setattr__(self, 'weights', dict(self.weights))


@dataclass
class CandidateEvidence:
    adapter_namespace: str
    created_at: datetime | None = None
    previous_metric: MetricObservation | None = None
    current_metric: MetricObservation | None = None
    factors: dict[str, FactorResult | float | None] = field(default_factory=dict)
    metrics_permitted: bool = False
    ranking_permitted: bool = False


@dataclass(frozen=True)
class RankingResult:
    score: float | None
    coverage: float
    factors: dict[str, FactorResult]
    weights: dict[str, float]
    version: str
    evaluated_at: datetime
    provisional: bool = True
    classification: str = 'link-only'


def freshness_score(created_at: datetime | None, evaluated_at: datetime) -> FactorResult:
    now = _aware(evaluated_at)
    if created_at is None:
        return FactorResult(None, 'Creation time is unknown', evidence_kind='provider_metadata')
    age = (now - _aware(created_at)).total_seconds() / 60
    if age < 0:
        return FactorResult(None, 'Creation time is in the future', evidence_kind='provider_metadata')
    for end, score in ((15, 100), (30, 95), (60, 85), (180, 70), (360, 55), (720, 40), (1440, 25)):
        if age < end:
            return FactorResult(score, f'Age {age:.3f} minutes', evidence_kind='provider_metadata')
    return FactorResult(10, f'Age {age:.3f} minutes', evidence_kind='provider_metadata')


def velocity(previous: MetricObservation | None, current: MetricObservation,
             reference_vpm: float = 10, *, evaluated_at: datetime | None = None,
             max_sample_age: timedelta = timedelta(hours=24)) -> FactorResult:
    reference = _finite(reference_vpm)
    if reference <= 0 or max_sample_age <= timedelta(0):
        raise ValueError('Velocity reference and sample age must be positive')
    if previous is None:
        return FactorResult(None, 'Two independent samples are required', evidence_kind='provider_metric')
    now = _aware(evaluated_at if evaluated_at is not None else current.observed_at)
    before, after = _aware(previous.observed_at), _aware(current.observed_at)
    evidence = (previous.observation_id, current.observation_id)
    if previous.observation_id == current.observation_id:
        return FactorResult(None, 'Repeated response is not a new observation', evidence, 'provider_metric')
    if before > now or after > now:
        return FactorResult(None, 'Sample time is in the future', evidence, 'provider_metric')
    if now - before >= max_sample_age or now - after >= max_sample_age:
        return FactorResult(None, 'Metric sample is stale', evidence, 'provider_metric')
    elapsed = (after - before).total_seconds() / 60
    if elapsed <= 0:
        return FactorResult(None, 'Sample interval must be positive', evidence, 'provider_metric')
    if current.views < previous.views:
        return FactorResult(None, 'View counter decreased; growth is unknown', evidence, 'provider_metric')
    vpm = (current.views - previous.views) / elapsed
    return FactorResult(min(100, 100 * vpm / reference), f'{vpm:.6f} views/minute', evidence, 'provider_metric')


def rank_candidate(candidate: CandidateEvidence, config: RankingConfig,
                   evaluated_at: datetime) -> RankingResult:
    now = _aware(evaluated_at)
    if type(candidate.ranking_permitted) is not bool or type(candidate.metrics_permitted) is not bool:
        raise ValueError('Ranking permission fields must be booleans')
    if set(candidate.factors) - DEFAULT_WEIGHTS.keys():
        raise ValueError('Unknown ranking factor')
    factors = {name: FactorResult(None, 'Evidence is unknown') for name in DEFAULT_WEIGHTS}
    if not candidate.ranking_permitted:
        factors = {name: FactorResult(None, 'Provider use is not cleared') for name in DEFAULT_WEIGHTS}
    else:
        metric_allowed = candidate.metrics_permitted and candidate.adapter_namespace != 'youtube'
        for name, evidence in candidate.factors.items():
            if evidence is None:
                continue
            factor = evidence if isinstance(evidence, FactorResult) else FactorResult(evidence, 'Supplied human evidence')
            if factor.evidence_kind == 'provider_metric' and not metric_allowed:
                factors[name] = FactorResult(None, 'Provider metric-derived ranking is not permitted')
            else:
                factors[name] = factor
        # Provider-derived freshness/velocity cannot be smuggled through factor overrides.
        if candidate.adapter_namespace in ('twitch', 'youtube') or 'freshness' not in candidate.factors:
            factors['freshness'] = freshness_score(candidate.created_at, now)
        if candidate.adapter_namespace in ('twitch', 'youtube'):
            factors['velocity'] = FactorResult(None, 'Metric-derived ranking is not permitted', evidence_kind='provider_metric')
        if metric_allowed and candidate.current_metric is not None:
            factors['velocity'] = velocity(candidate.previous_metric, candidate.current_metric,
                config.velocity_reference_vpm, evaluated_at=now, max_sample_age=config.max_sample_age)
    total_weight = math.fsum(config.weights.values())
    known_weight = math.fsum(weight for name, weight in config.weights.items() if factors[name].value is not None)
    score = None if not known_weight else math.fsum(
        weight * factors[name].value for name, weight in config.weights.items()
        if factors[name].value is not None) / known_weight
    return RankingResult(score, known_weight / total_weight, factors, dict(config.weights), config.version, now)
