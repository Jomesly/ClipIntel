"""Policy fixtures validate fail-closed decisions; no data is deleted here."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import pytest

NOW = datetime(2026, 11, 29, 16, 0, tzinfo=timezone.utc)


def permitted_policy(**changes):
    from clipintel.discovery.retention import RetentionPolicy
    policy = RetentionPolicy(allowed_uses=frozenset({'discovery', 'ranking'}),
                             authority_reference='fixture-provider-grant',
                             authority_checked_at=NOW - timedelta(days=1),
                             authority_expires_at=NOW + timedelta(days=30))
    return replace(policy, **changes)


def ready():
    from clipintel.discovery.retention import LiveReadiness
    return LiveReadiness(use_authorized=True, storage_authorized=True, erasure_approved=True,
                         privacy_notice_published=True, secure_session_verified=True,
                         shutdown_lifecycle_verified=True)


def test_live_collection_disabled_without_compliant_retention_authority():
    from clipintel.discovery.retention import RetentionPolicy, check_live_readiness
    decision = check_live_readiness(RetentionPolicy(), ready(), NOW)
    assert decision.allowed is False
    assert 'provider_authority_missing' in decision.reasons
    assert 'discovery_use_not_authorized' in decision.reasons


@pytest.mark.parametrize('missing', [
    'use_authorized', 'storage_authorized', 'erasure_approved',
    'privacy_notice_published', 'secure_session_verified', 'shutdown_lifecycle_verified',
])
def test_every_live_gate_must_be_satisfied(missing):
    from clipintel.discovery.retention import check_live_readiness
    decision = check_live_readiness(permitted_policy(), replace(ready(), **{missing: False}), NOW)
    assert decision.allowed is False
    assert missing in decision.reasons


def test_private_credentials_do_not_override_policy_and_shutdown_gates():
    from clipintel.discovery.retention import check_live_readiness
    decision = check_live_readiness(permitted_policy(), ready(), NOW)
    assert decision.allowed is True
    assert decision.reasons == ()
    decision = check_live_readiness(permitted_policy(authority_expires_at=NOW), ready(), NOW)
    assert decision.allowed is False
    assert 'provider_authority_expired' in decision.reasons
    assert check_live_readiness(permitted_policy(revoked=True), ready(), NOW).allowed is False


def test_user_approval_does_not_create_extended_provider_storage_rights():
    from clipintel.discovery.retention import RetentionPolicy
    with pytest.raises(ValueError):
        RetentionPolicy(expire_after=timedelta(days=30))
    with pytest.raises(ValueError):
        RetentionPolicy(extended_retention=True, expire_after=timedelta(days=30))
    policy = permitted_policy(extended_retention=True, expire_after=timedelta(days=30))
    assert policy.expire_after == timedelta(days=30)


@pytest.mark.parametrize('kind', ['metadata', 'metric', 'ranking', 'binding', 'cursor', 'backup', 'selected'])
def test_all_identifying_copies_expire_at_24_hours_without_loopholes(kind):
    from clipintel.discovery.retention import ProviderRecord, preview_expiry
    record = ProviderRecord('fixture-id', NOW - timedelta(hours=24), kind=kind,
                             expires_at=NOW + timedelta(days=365))
    preview = preview_expiry([record], permitted_policy(), NOW)
    assert preview.record_ids == ('fixture-id',)
    assert preview.counts == {kind: 1}
    assert preview.total_records == 1


def test_cleanup_target_is_before_expiry_and_cannot_extend_from_reuse():
    from clipintel.discovery.retention import ProviderRecord, preview_expiry
    old = ProviderRecord('old', NOW - timedelta(hours=23))
    fresh = ProviderRecord('fresh', NOW - timedelta(hours=22, minutes=59))
    preview = preview_expiry([old, fresh], permitted_policy(), NOW)
    assert preview.record_ids == ('old',)
    assert len(preview.digest) == 64
    assert preview_expiry([fresh, old], permitted_policy(), NOW).digest == preview.digest


def test_revoked_data_is_selected_immediately_and_not_restored():
    from clipintel.discovery.retention import ProviderRecord, check_restore, preview_expiry
    record = ProviderRecord('revoked', NOW, revoked=True)
    assert preview_expiry([record], permitted_policy(), NOW).record_ids == ('revoked',)
    restore = check_restore(permitted_policy(), [record], NOW)
    assert restore.allowed is False
    assert restore.expired_record_ids == ('revoked',)


def test_nonidentifying_counters_have_bounded_seven_day_retention():
    from clipintel.discovery.retention import ProviderRecord, preview_expiry
    records = [ProviderRecord('counter', NOW - timedelta(days=7), kind='counter', identifying=False),
               ProviderRecord('recent-counter', NOW - timedelta(days=6), kind='counter', identifying=False)]
    assert preview_expiry(records, permitted_policy(), NOW).record_ids == ('counter',)


def test_provider_identifier_cannot_be_laundered_as_counter():
    from clipintel.discovery.retention import ProviderRecord, preview_expiry
    record = ProviderRecord('provider-id', NOW - timedelta(hours=24), kind='counter', identifying=True)
    assert preview_expiry([record], permitted_policy(), NOW).record_ids == ('provider-id',)


def test_restore_rejects_expiry_and_revoked_policy_before_exposure():
    from clipintel.discovery.retention import ProviderRecord, check_restore
    records = [ProviderRecord('expired', NOW - timedelta(hours=24)), ProviderRecord('fresh', NOW)]
    result = check_restore(permitted_policy(), records, NOW)
    assert result.allowed is False
    assert result.expired_record_ids == ('expired',)
    assert check_restore(permitted_policy(), [records[1]], NOW).allowed is True
    assert check_restore(permitted_policy(revoked=True), [records[1]], NOW).allowed is False


def test_restore_requires_current_authorized_discovery_use():
    from clipintel.discovery.retention import ProviderRecord, check_restore
    result = check_restore(permitted_policy(allowed_uses=frozenset()), [ProviderRecord('fresh', NOW)], NOW)
    assert result.allowed is False
    assert 'discovery_use_not_authorized' in result.reasons


def test_unknown_readiness_values_cannot_enable_collection():
    from clipintel.discovery.retention import LiveReadiness
    with pytest.raises(ValueError):
        LiveReadiness(shutdown_lifecycle_verified='false')


def test_digest_changes_when_deletion_set_or_policy_changes():
    from clipintel.discovery.retention import ProviderRecord, preview_expiry
    records = [ProviderRecord('old', NOW - timedelta(days=2))]
    original = preview_expiry(records, permitted_policy(), NOW)
    assert preview_expiry(records + [ProviderRecord('other', NOW - timedelta(days=2))],
                          permitted_policy(), NOW).digest != original.digest
    assert preview_expiry(records, permitted_policy(version='fixture-v2'), NOW).digest != original.digest


def test_erasure_authorization_requires_matching_current_preview():
    from clipintel.discovery.retention import ErasureAuthorization, ProviderRecord, authorize_erasure, preview_expiry
    preview = preview_expiry([ProviderRecord('old', NOW - timedelta(days=2))], permitted_policy(), NOW)
    denied = authorize_erasure(preview, ErasureAuthorization(), NOW)
    assert denied.allowed is False
    authorization = ErasureAuthorization(approved=True, preview_digest=preview.digest,
                                          approval_reference='fixture-user-approval',
                                          approved_at=NOW)
    assert authorize_erasure(preview, authorization, NOW).allowed is True
    assert authorize_erasure(preview, replace(authorization, preview_digest='stale'), NOW).allowed is False
    assert authorize_erasure(preview, replace(authorization, approved_at=NOW - timedelta(hours=1)), NOW).allowed is False


def test_naive_or_future_acquisition_timestamp_does_not_restore():
    from clipintel.discovery.retention import ProviderRecord, check_restore
    with pytest.raises(ValueError, match='timezone'):
        ProviderRecord('naive', NOW.replace(tzinfo=None))
    assert check_restore(permitted_policy(), [ProviderRecord('future', NOW + timedelta(seconds=1))], NOW).allowed is False
