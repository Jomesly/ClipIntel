"""Transactional, conservative local quota estimates; no network or secrets."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

from clipintel.discovery.models import stamp, utc
from clipintel.management.errors import ManagementError

PACIFIC = ZoneInfo('America/Los_Angeles')
ENDPOINTS = frozenset(('channels', 'playlistItems', 'videos'))


def pacific_day(now):
    return utc(now).astimezone(PACIFIC).date().isoformat()


def next_reset(now):
    local = utc(now).astimezone(PACIFIC)
    return datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), PACIFIC).astimezone(timezone.utc)


@dataclass(frozen=True)
class QuotaReservation:
    id: str
    owner_id: str
    provider: str
    project_reference: str
    quota_day: str
    bucket: str
    endpoint: str
    units: int


class YouTubeQuota:
    def __init__(self, store, project_reference, clock=None, *, console_limit=10_000):
        if not isinstance(project_reference, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}', project_reference):
            raise ValueError('Use a nonsecret project reference label')
        if type(console_limit) is not int or console_limit < 1:
            raise ValueError('A positive console quota is required')
        self.store, self.project_reference = store, project_reference
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.limit = min(console_limit, 8000)
        self.db, self.owner = store.db, store.owner

    def _key(self, day):
        return (self.owner, 'youtube', self.project_reference, day, 'ordinary')

    def _blocked_key(self, day):
        digest = hashlib.sha256(self.project_reference.encode()).hexdigest()
        return f'youtube-quota-block:{digest}:{day}'

    def status(self, now=None):
        day = pacific_day(now or self.clock())
        row = self.db.execute('SELECT reserved_units,attempted_units FROM provider_quota_days '
            'WHERE owner_id=? AND provider=? AND project_reference=? AND quota_day=? AND bucket=?', self._key(day)).fetchone()
        reserved, attempted = (row['reserved_units'], row['attempted_units']) if row else (0, 0)
        blocked = self.db.execute('SELECT 1 FROM settings WHERE owner_id=? AND key=?',
            (self.owner, self._blocked_key(day))).fetchone() is not None
        return {'project_reference': self.project_reference, 'quota_day': day, 'bucket': 'ordinary',
                'limit_units': self.limit, 'reserved_units': reserved, 'attempted_units': attempted,
                'remaining_local_units': 0 if blocked else max(0, self.limit-reserved-attempted),
                'blocked': blocked, 'estimate_only': True, 'reset_at': stamp(next_reset(now or self.clock()))}

    def reserve(self, endpoint, now=None):
        if endpoint not in ENDPOINTS:
            raise ManagementError(422, 'quota_endpoint', 'Unsupported quota endpoint.')
        now = utc(now or self.clock())
        day = pacific_day(now)
        with self.store.store.transaction():
            if getattr(self.store.store,'sync_schema',False):
                binding=self.db.execute('SELECT mode FROM sync_quota_bindings WHERE owner_id=? AND project_reference=?',(self.owner,self.project_reference)).fetchone()
                if binding and binding['mode']!='local':raise ManagementError(409,'quota_coordinator_required','This project requires the shared quota coordinator.')
            self.store.capacity(reservation=8192)
            status = self.status(now)
            if status['remaining_local_units'] < 1:
                raise ManagementError(429, 'quota_exhausted', 'Local quota budget is exhausted; wait for Pacific reset.')
            self.db.execute('INSERT INTO provider_quota_days(owner_id,provider,project_reference,quota_day,bucket) '
                'VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING', self._key(day))
            self.db.execute('UPDATE provider_quota_days SET reserved_units=reserved_units+1,revision=revision+1 '
                'WHERE owner_id=? AND provider=? AND project_reference=? AND quota_day=? AND bucket=?', self._key(day))
            reservation = QuotaReservation(str(uuid4()), self.owner, 'youtube', self.project_reference, day, 'ordinary', endpoint, 1)
            self.db.execute('INSERT INTO provider_quota_reservations(id,owner_id,provider,project_reference,quota_day,bucket,'
                'endpoint,units,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                (reservation.id, self.owner, 'youtube', self.project_reference, day, 'ordinary', endpoint, 1, 'reserved', stamp(now)))
        return reservation

    def _row(self, reservation):
        if not isinstance(reservation, QuotaReservation) or reservation.owner_id != self.owner or reservation.project_reference != self.project_reference:
            raise ManagementError(409, 'quota_reservation', 'Quota reservation does not belong to this project.')
        row = self.db.execute('SELECT * FROM provider_quota_reservations WHERE owner_id=? AND id=?', (self.owner, reservation.id)).fetchone()
        if not row or any(row[name] != getattr(reservation, name) for name in ('provider', 'project_reference', 'quota_day', 'bucket', 'endpoint', 'units')):
            raise ManagementError(409, 'quota_reservation', 'Quota reservation changed or is unavailable.')
        return row

    def record_attempt(self, reservation):
        with self.store.store.transaction():
            row = self._row(reservation)
            if row['state'] == 'released':
                raise ManagementError(409, 'quota_reservation', 'Released quota cannot be used.')
            if row['state'] != 'reserved':
                return
            self.db.execute('UPDATE provider_quota_days SET reserved_units=reserved_units-?,attempted_units=attempted_units+?,revision=revision+1 '
                'WHERE owner_id=? AND provider=? AND project_reference=? AND quota_day=? AND bucket=?',
                (row['units'], row['units'], *self._key(row['quota_day'])))
            self.db.execute("UPDATE provider_quota_reservations SET state='attempted',attempted_at=? WHERE owner_id=? AND id=?",
                (stamp(self.clock()), self.owner, row['id']))

    def finish(self, reservation, outcome):
        if not isinstance(outcome, str) or not re.fullmatch(r'[a-z_-]{1,60}', outcome):
            raise ValueError('Use a safe quota outcome code')
        with self.store.store.transaction():
            row = self._row(reservation)
            if row['state'] in ('finished', 'released'):
                return
            if row['state'] == 'reserved' and outcome == 'cancelled-before-attempt':
                self.db.execute('UPDATE provider_quota_days SET reserved_units=reserved_units-?,revision=revision+1 '
                    'WHERE owner_id=? AND provider=? AND project_reference=? AND quota_day=? AND bucket=?', (row['units'], *self._key(row['quota_day'])))
                state = 'released'
            else:
                # Unknown send state is charged even if the caller missed record_attempt.
                if row['state'] == 'reserved':
                    self.record_attempt(reservation)
                state = 'finished'
            self.db.execute('UPDATE provider_quota_reservations SET state=?,finished_at=?,outcome_code=? WHERE owner_id=? AND id=?',
                (state, stamp(self.clock()), outcome, self.owner, row['id']))
            if outcome == 'quota_exceeded':
                self.db.execute('INSERT INTO settings(owner_id,key,value) VALUES(?,?,?) ON CONFLICT(owner_id,key) DO UPDATE SET value=excluded.value',
                    (self.owner, self._blocked_key(row['quota_day']), 'true'))
