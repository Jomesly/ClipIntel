"""Pure provider lifecycle decisions. This module never deletes rows or files."""
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Iterable


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('Timestamp requires a timezone')
    return value.astimezone(timezone.utc)


@dataclass(frozen=True)
class RetentionPolicy:
    version: str = 'twitch-unextended-v1'
    allowed_uses: frozenset[str] = frozenset()
    refresh_after: timedelta = timedelta(hours=23)
    expire_after: timedelta = timedelta(hours=24)
    authority_reference: str = ''
    authority_checked_at: datetime | None = None
    authority_expires_at: datetime | None = None
    extended_retention: bool = False
    revoked: bool = False

    def __post_init__(self):
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError('A policy version is required')
        if self.refresh_after <= timedelta(0) or self.expire_after <= timedelta(0):
            raise ValueError('Retention intervals must be positive')
        if self.refresh_after > self.expire_after:
            raise ValueError('Cleanup target cannot follow expiry')
        if type(self.extended_retention) is not bool or type(self.revoked) is not bool:
            raise ValueError('Policy flags must be booleans')
        if self.expire_after > timedelta(hours=24) and not self.extended_retention:
            raise ValueError('Unextended provider cache cannot exceed 24 hours')
        if self.extended_retention and not (self.authority_reference.strip() and self.authority_checked_at):
            raise ValueError('Extended provider retention requires evidenced authority')
        if self.authority_checked_at is not None:
            _aware(self.authority_checked_at)
        if self.authority_expires_at is not None:
            _aware(self.authority_expires_at)
            if self.authority_checked_at is None or self.authority_expires_at <= self.authority_checked_at:
                raise ValueError('Authority expiry must follow the check time')
        object.__setattr__(self, 'allowed_uses', frozenset(self.allowed_uses))


@dataclass(frozen=True)
class LiveReadiness:
    use_authorized: bool = False
    storage_authorized: bool = False
    erasure_approved: bool = False
    privacy_notice_published: bool = False
    secure_session_verified: bool = False
    shutdown_lifecycle_verified: bool = False

    def __post_init__(self):
        if any(type(getattr(self, field.name)) is not bool for field in fields(self)):
            raise ValueError('Readiness flags must be booleans')


@dataclass(frozen=True)
class GateDecision:
    allowed: bool
    reasons: tuple[str, ...] = ()


def _authority_reasons(policy: RetentionPolicy, now: datetime) -> list[str]:
    reasons = []
    if not policy.authority_reference.strip() or policy.authority_checked_at is None:
        reasons.append('provider_authority_missing')
    elif _aware(policy.authority_checked_at) > now:
        reasons.append('provider_authority_check_in_future')
    if policy.authority_expires_at is not None and _aware(policy.authority_expires_at) <= now:
        reasons.append('provider_authority_expired')
    if policy.revoked:
        reasons.append('provider_authority_revoked')
    return reasons


def check_live_readiness(policy: RetentionPolicy, readiness: LiveReadiness,
                         now: datetime) -> GateDecision:
    """An approval flag alone cannot attest provider authority or offline erasure."""
    current = _aware(now)
    reasons = _authority_reasons(policy, current)
    if 'discovery' not in policy.allowed_uses:
        reasons.append('discovery_use_not_authorized')
    reasons.extend(field.name for field in fields(readiness) if not getattr(readiness, field.name))
    return GateDecision(not reasons, tuple(reasons))


@dataclass(frozen=True)
class ProviderRecord:
    record_id: str
    acquired_at: datetime
    kind: str = 'metadata'
    identifying: bool = True
    revoked: bool = False
    expires_at: datetime | None = None

    def __post_init__(self):
        _aware(self.acquired_at)
        if self.expires_at is not None:
            _aware(self.expires_at)
        if not self.record_id or not self.kind:
            raise ValueError('Record identity and kind are required')
        if type(self.identifying) is not bool or type(self.revoked) is not bool:
            raise ValueError('Record flags must be booleans')
        if not self.identifying and self.kind != 'counter':
            raise ValueError('Only nonidentifying operational counters have the counter policy')


def record_expiry(record: ProviderRecord, policy: RetentionPolicy) -> datetime:
    """Use original acquisition, never cache-read time; all identifying copies count."""
    duration = policy.expire_after if record.identifying else timedelta(days=7)
    expiry = _aware(record.acquired_at) + duration
    if record.expires_at is not None:
        expiry = min(expiry, _aware(record.expires_at))
    return expiry


@dataclass(frozen=True)
class ErasurePreview:
    record_ids: tuple[str, ...]
    counts: dict[str, int]
    digest: str
    total_records: int
    evaluated_at: datetime
    policy_version: str


def preview_expiry(records: Iterable[ProviderRecord], policy: RetentionPolicy,
                   now: datetime) -> ErasurePreview:
    current = _aware(now)
    selected = []
    authority_invalid = policy.revoked or (policy.authority_expires_at is not None and
                                          _aware(policy.authority_expires_at) <= current)
    for record in records:
        target = record_expiry(record, policy)
        if record.identifying:
            target = min(target, _aware(record.acquired_at) + policy.refresh_after)
        if record.revoked or (authority_invalid and record.identifying) or current >= target:
            selected.append(record)
    selected.sort(key=lambda record: (record.kind, record.record_id))
    counts = {}
    for record in selected:
        counts[record.kind] = counts.get(record.kind, 0) + 1
    payload = {'version': policy.version, 'expiry_seconds': policy.expire_after.total_seconds(),
               'cleanup_seconds': policy.refresh_after.total_seconds(),
               'revoked': policy.revoked, 'authority': policy.authority_reference,
               'records': [(record.kind, record.record_id, _aware(record.acquired_at).isoformat(),
                            record_expiry(record, policy).isoformat(), record.revoked) for record in selected]}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return ErasurePreview(tuple(record.record_id for record in selected), counts, digest,
                          len(selected), current, policy.version)


@dataclass(frozen=True)
class ErasureAuthorization:
    approved: bool = False
    preview_digest: str = ''
    approval_reference: str = ''
    approved_at: datetime | None = None


def authorize_erasure(preview: ErasurePreview, authorization: ErasureAuthorization,
                       now: datetime) -> GateDecision:
    current = _aware(now)
    reasons = []
    if authorization.approved is not True or not authorization.approval_reference.strip():
        reasons.append('erasure_not_approved')
    if authorization.preview_digest != preview.digest:
        reasons.append('erasure_preview_changed')
    if authorization.approved_at is None:
        reasons.append('erasure_approval_time_missing')
    else:
        approved = _aware(authorization.approved_at)
        if approved > current or current - approved >= timedelta(minutes=15) or approved < preview.evaluated_at:
            reasons.append('erasure_approval_expired_or_stale')
    if current < preview.evaluated_at or current - preview.evaluated_at >= timedelta(minutes=15):
        reasons.append('erasure_preview_expired')
    return GateDecision(not reasons, tuple(reasons))


@dataclass(frozen=True)
class RestoreDecision:
    allowed: bool
    reasons: tuple[str, ...]
    expired_record_ids: tuple[str, ...]


def check_restore(policy: RetentionPolicy, snapshot_manifest: Iterable[ProviderRecord],
                   now: datetime) -> RestoreDecision:
    current = _aware(now)
    reasons = _authority_reasons(policy, current)
    if 'discovery' not in policy.allowed_uses:
        reasons.append('discovery_use_not_authorized')
    expired = []
    for record in snapshot_manifest:
        if record.revoked or record_expiry(record, policy) <= current or _aware(record.acquired_at) > current:
            expired.append(record.record_id)
    if expired:
        reasons.append('snapshot_contains_expired_revoked_or_future_data')
    return RestoreDecision(not reasons, tuple(reasons), tuple(sorted(expired)))
