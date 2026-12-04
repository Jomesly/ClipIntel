"""Durable local estimates, never claims about Google's remaining quota."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from clipintel.discovery.store import DiscoveryStore
from clipintel.integrations.youtube_quota import YouTubeQuota, pacific_day
from clipintel.management.errors import ManagementError

NOW = datetime(2026, 11, 29, 16, tzinfo=timezone.utc)


def test_pacific_midnight_and_dst():
    assert pacific_day(datetime(2026, 7, 1, 6, 59, tzinfo=timezone.utc)) == '2026-06-30'
    assert pacific_day(datetime(2026, 7, 1, 7, tzinfo=timezone.utc)) == '2026-07-01'
    assert pacific_day(datetime(2026, 12, 1, 7, 59, tzinfo=timezone.utc)) == '2026-11-30'
    assert pacific_day(datetime(2026, 12, 1, 8, tzinfo=timezone.utc)) == '2026-12-01'


def test_reserve_attempt_finish_idempotent_and_restart(store):
    first = YouTubeQuota(DiscoveryStore(store), 'fixture-project', console_limit=3)
    reservation = first.reserve('videos', NOW)
    first.record_attempt(reservation)
    first.record_attempt(reservation)
    first.finish(reservation, 'success')
    first.finish(reservation, 'success')
    second = YouTubeQuota(DiscoveryStore(store), 'fixture-project', console_limit=3)
    assert second.status(NOW)['attempted_units'] == 1
    assert second.status(NOW)['reserved_units'] == 0
    second.reserve('channels', NOW)
    second.reserve('playlistItems', NOW)
    with pytest.raises(ManagementError, match='quota'):
        second.reserve('channels', NOW)


def test_only_proven_unsent_can_release_and_original_day_is_kept(store):
    quota = YouTubeQuota(DiscoveryStore(store), 'fixture-project', console_limit=2)
    unsent = quota.reserve('channels', NOW)
    quota.finish(unsent, 'cancelled-before-attempt')
    quota.finish(unsent, 'cancelled-before-attempt')
    sent = quota.reserve('videos', NOW)
    quota.record_attempt(sent)
    quota.finish(sent, 'cancelled-before-attempt')
    assert quota.status(NOW)['attempted_units'] == 1
    assert quota.status(NOW + timedelta(days=1))['attempted_units'] == 0
    assert sent.quota_day == pacific_day(NOW)


def test_crash_reservations_remain_charged_and_project_rotation_shares(store):
    quota = YouTubeQuota(DiscoveryStore(store), 'fixture-project', console_limit=1)
    quota.reserve('videos', NOW)
    restarted = YouTubeQuota(DiscoveryStore(store), 'fixture-project', console_limit=1)
    with pytest.raises(ManagementError):
        restarted.reserve('channels', NOW)
    assert restarted.status(NOW)['reserved_units'] == 1


def test_provider_quota_exhaustion_blocks_persistently_until_reset(store):
    quota = YouTubeQuota(DiscoveryStore(store), 'fixture-project', console_limit=5)
    reservation = quota.reserve('videos', NOW)
    quota.record_attempt(reservation)
    quota.finish(reservation, 'quota_exceeded')
    with pytest.raises(ManagementError):
        YouTubeQuota(DiscoveryStore(store), 'fixture-project', console_limit=5).reserve('videos', NOW)
    assert quota.reserve('videos', NOW + timedelta(days=1)).quota_day != reservation.quota_day


def test_reservation_cannot_be_retagged_to_another_project_owner_or_endpoint(store):
    quota = YouTubeQuota(DiscoveryStore(store), 'fixture-project')
    reservation = quota.reserve('channels', NOW)
    other = YouTubeQuota(DiscoveryStore(store), 'other-project')
    with pytest.raises(ManagementError):
        other.record_attempt(reservation)
    with pytest.raises(ManagementError):
        quota.reserve('search', NOW)


@pytest.mark.parametrize('project', ['', 'a/b', 'key=secret', 'x'*121])
def test_project_is_a_nonsecret_reference(store, project):
    with pytest.raises(ValueError):
        YouTubeQuota(DiscoveryStore(store), project)


def test_reservation_honors_metadata_capacity_before_any_write(store, monkeypatch):
    discovery=DiscoveryStore(store)
    def full(*args, **kwargs):
        raise ManagementError(409,'storage_reserve','Metadata budget is exhausted.')
    monkeypatch.setattr(discovery,'capacity',full)
    with pytest.raises(ManagementError):
        YouTubeQuota(discovery,'fixture-project').reserve('videos',NOW)
    assert store.conn.execute('SELECT count(*) FROM provider_quota_reservations').fetchone()[0] == 0
    assert store.conn.execute('SELECT count(*) FROM provider_quota_days').fetchone()[0] == 0
