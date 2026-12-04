"""Deterministic ranking fixtures; these are not live-provider evidence."""
from datetime import datetime, timedelta, timezone
import math
import pytest

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize('minutes,expected', [
    (0, 100), (14.999, 100), (15, 95), (29.999, 95), (30, 85),
    (59.999, 85), (60, 70), (179.999, 70), (180, 55),
    (359.999, 55), (360, 40), (719.999, 40), (720, 25),
    (1439.999, 25), (1440, 10), (3000, 10),
])
def test_freshness_exact_boundaries(minutes, expected):
    from clipintel.discovery.ranking import freshness_score
    result = freshness_score(NOW - timedelta(minutes=minutes), NOW)
    assert result.value == expected


def test_unknown_and_future_creation_are_unknown_not_zero():
    from clipintel.discovery.ranking import freshness_score
    for created_at in (None, NOW + timedelta(seconds=1)):
        result = freshness_score(created_at, NOW)
        assert result.value is None
        assert result.reason


def test_naive_timestamps_are_rejected():
    from clipintel.discovery.ranking import freshness_score
    with pytest.raises(ValueError, match='timezone'):
        freshness_score(NOW.replace(tzinfo=None), NOW)


def test_single_sample_zero_elapsed_counter_reset_unknown():
    from clipintel.discovery.ranking import MetricObservation, velocity
    current = MetricObservation(100, NOW, 'sample-2')
    for previous in (None, MetricObservation(90, NOW, 'sample-1'),
                     MetricObservation(110, NOW - timedelta(minutes=1), 'sample-1'),
                     MetricObservation(90, NOW + timedelta(minutes=1), 'sample-1')):
        result = velocity(previous, current, evaluated_at=NOW)
        assert result.value is None
        assert result.reason


def test_two_independent_snapshots_have_normalized_velocity():
    from clipintel.discovery.ranking import MetricObservation, velocity
    before = MetricObservation(100, NOW - timedelta(minutes=1), 'first')
    after = MetricObservation(110, NOW, 'second')
    result = velocity(before, after, evaluated_at=NOW)
    assert result.value == 100
    assert result.evidence_ids == ('first', 'second')
    assert velocity(before, after, reference_vpm=20, evaluated_at=NOW).value == 50
    assert velocity(before, MetricObservation(100, NOW, 'second'), evaluated_at=NOW).value == 0


def test_repeated_response_and_stale_samples_cannot_create_growth():
    from clipintel.discovery.ranking import MetricObservation, velocity
    old = MetricObservation(100, NOW - timedelta(minutes=1), 'same-response')
    new = MetricObservation(110, NOW, 'same-response')
    assert velocity(old, new, evaluated_at=NOW).value is None
    assert velocity(MetricObservation(10, NOW - timedelta(days=2), 'old'), new,
                    evaluated_at=NOW).value is None
    assert velocity(old, new, evaluated_at=NOW - timedelta(minutes=2)).value is None


def test_partial_coverage_no_approval():
    from clipintel.discovery.ranking import CandidateEvidence, RankingConfig, rank_candidate
    result = rank_candidate(CandidateEvidence('twitch', created_at=NOW, ranking_permitted=True),
                            RankingConfig(), NOW)
    assert result.score == 100
    assert result.coverage == pytest.approx(0.20)
    assert result.provisional is True
    assert result.classification == 'link-only'
    assert result.factors['velocity'].value is None
    assert result.factors['entertainment'].value is None


def test_two_snapshots_and_policy_gates():
    from clipintel.discovery.ranking import CandidateEvidence, MetricObservation, RankingConfig, rank_candidate
    candidate = CandidateEvidence('twitch', created_at=NOW, ranking_permitted=True,
                                  metrics_permitted=True,
                                  previous_metric=MetricObservation(100, NOW - timedelta(minutes=1), 'a'),
                                  current_metric=MetricObservation(110, NOW, 'b'))
    result = rank_candidate(candidate, RankingConfig(), NOW)
    assert result.score == 100
    assert result.coverage == pytest.approx(0.45)
    candidate.metrics_permitted = False
    candidate.factors['velocity'] = 100
    result = rank_candidate(candidate, RankingConfig(), NOW)
    assert result.coverage == pytest.approx(0.20)
    assert result.factors['velocity'].value is None
    candidate.ranking_permitted = False
    result = rank_candidate(candidate, RankingConfig(), NOW)
    assert result.score is None
    assert result.coverage == 0


def test_youtube_statistics_cannot_change_any_ranking_factor():
    from clipintel.discovery.ranking import CandidateEvidence, FactorResult, MetricObservation, RankingConfig, rank_candidate
    candidate = CandidateEvidence('youtube', created_at=NOW, ranking_permitted=True,
                                  metrics_permitted=True,
                                  previous_metric=MetricObservation(100, NOW - timedelta(minutes=1), 'a'),
                                  current_metric=MetricObservation(110, NOW, 'b'),
                                  factors={'velocity': 100,
                                           'entertainment': FactorResult(99, 'imported API statistic',
                                                                         evidence_kind='provider_metric')})
    result = rank_candidate(candidate, RankingConfig(), NOW)
    assert result.factors['velocity'].value is None
    assert result.factors['entertainment'].value is None
    assert result.coverage == pytest.approx(0.20)


def test_full_example_is_90():
    from clipintel.discovery.ranking import CandidateEvidence, RankingConfig, rank_candidate
    candidate = CandidateEvidence('manual', ranking_permitted=True, factors={
        'velocity': 90, 'freshness': 85, 'entertainment': 95, 'hook': 90,
        'relevance': 100, 'context': 80, 'suitability': 90,
    })
    result = rank_candidate(candidate, RankingConfig(), NOW)
    assert result.score == pytest.approx(90.0)
    assert result.coverage == 1
    assert result.provisional is True
    assert result.classification == 'link-only'


def test_config_versions_do_not_mutate_prior_results():
    from clipintel.discovery.ranking import CandidateEvidence, RankingConfig, rank_candidate
    candidate = CandidateEvidence('manual', ranking_permitted=True,
                                  factors={'freshness': 100, 'velocity': 0})
    original = rank_candidate(candidate, RankingConfig(), NOW)
    revised = rank_candidate(candidate, RankingConfig(version='fixture-v2',
                             weights={'freshness': 1, 'velocity': 1}), NOW)
    assert original.score == pytest.approx(44.4444444444)
    assert original.coverage == pytest.approx(0.45)
    assert original.version == 'discovery-v1'
    assert revised.score == 50
    assert revised.version == 'fixture-v2'


@pytest.mark.parametrize('bad', [-1, 101, math.inf, math.nan, True])
def test_invalid_factor_values_are_rejected(bad):
    from clipintel.discovery.ranking import CandidateEvidence, RankingConfig, rank_candidate
    with pytest.raises(ValueError):
        rank_candidate(CandidateEvidence('manual', ranking_permitted=True,
                       factors={'hook': bad}), RankingConfig(), NOW)


@pytest.mark.parametrize('bad', [0, -1, math.inf, math.nan, True])
def test_invalid_velocity_reference_is_rejected(bad):
    from clipintel.discovery.ranking import RankingConfig
    with pytest.raises(ValueError):
        RankingConfig(velocity_reference_vpm=bad)
