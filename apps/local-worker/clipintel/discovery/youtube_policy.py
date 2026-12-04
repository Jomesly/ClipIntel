"""Independent public-metadata policy; no score/metrics permission exists here."""
from dataclasses import dataclass
from datetime import datetime, timedelta

from clipintel.management.errors import ManagementError
from .models import utc


@dataclass(frozen=True)
class YouTubeCachePolicy:
    version: str = 'youtube-public-v1'
    refresh_after: timedelta = timedelta(days=29)
    expire_after: timedelta = timedelta(days=30)
    allowed_uses: frozenset[str] = frozenset()
    authority_reference: str = ''
    authority_checked_at: datetime | None = None
    authority_expires_at: datetime | None = None
    revoked: bool = False

    def __post_init__(self):
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError('A policy version is required')
        if not timedelta(0) < self.refresh_after <= self.expire_after <= timedelta(days=30):
            raise ValueError('Public data must refresh or expire within thirty days')
        if type(self.revoked) is not bool or not isinstance(self.authority_reference, str):
            raise ValueError('Invalid policy authority')
        object.__setattr__(self, 'allowed_uses', frozenset(self.allowed_uses))
        if self.allowed_uses - {'discovery'}:
            raise ValueError('YouTube API metrics and derived scoring are disabled')
        for value in (self.authority_checked_at, self.authority_expires_at):
            if value is not None:
                utc(value)
        if self.authority_expires_at is not None and (self.authority_checked_at is None or self.authority_expires_at <= self.authority_checked_at):
            raise ValueError('Authority expiry must follow its check')


class ProviderPolicyRegistry:
    def __init__(self, policies):
        self.policies = dict(policies)

    def policy_for(self, namespace):
        if namespace not in self.policies:
            raise ManagementError(409, 'provider_policy_missing', 'This provider has no current policy.')
        return self.policies[namespace]
