"""Current read authority for retained provider graphs, without network access.

An expired identifying copy makes the provider endpoints unavailable until the
authorized lifecycle resolves it. This is a read barrier, not physical erasure.
The management/configuration API is outside this guard.
"""
from dataclasses import dataclass
import sqlite3

from clipintel.management.errors import ManagementError
from .models import stamp, utc
from .retention import _authority_reasons


ACQUISITION_TIMES = (
    ('provider_accounts', 'checked_at'), ('source_bindings', 'valid_from'),
    ('processing_jobs', 'created_at'), ('monitoring_runs', 'started_at'),
    ('content_items', 'acquired_at'), ('content_source_observations', 'observed_at'),
    ('metric_snapshots', 'observed_at'), ('ranking_results', 'evaluated_at'),
    ('sync_cursors','acquired_at'),('sync_inbox','acquired_at'),('sync_aliases','acquired_at'),
)
PROVENANCE_TABLES = ('provider_accounts', 'source_bindings', 'content_items', 'monitoring_runs','sync_cursors','sync_inbox','sync_aliases')


def _canonical_timestamp(column):
    # Application persistence uses models.stamp: six fractional digits and UTC.
    # Reject alternate/malformed forms instead of using SQLite's millisecond
    # date rounding, which loses the exact final valid microsecond at expiry.
    return (f"(typeof({column})='text' AND "
            f"{column} GLOB '????-??-??T??:??:??.??????+00:00' AND "
            f"julianday({column}) IS NOT NULL)")


def _unavailable():
    return ManagementError(409, 'provider_cache_unavailable',
        'Provider cache is expired, invalid or no longer authorized. Resolve the documented lifecycle before reading provider data.')


@dataclass(frozen=True)
class ReadAccess:
    has_provider_records: bool
    metrics_permitted: bool
    ranking_permitted: bool

    def redact(self, payload):
        """Copy output; persisted fixture provenance is the sole fixture bypass.

        Existing ranks may incorporate provider metrics, so removal of either
        metrics or ranking use suppresses the entire stored rank. It is never
        recomputed using revoked evidence. Routes must also reject hidden-score
        sorting/filtering when ranking_permitted is false for real records.
        """
        def copy(value, fixture=False):
            if isinstance(value, list):
                return [copy(child, fixture) for child in value]
            if not isinstance(value, dict):
                return value
            fixture = value.get('provenance', 'fixture' if fixture else 'provider') == 'fixture'
            result = {key: copy(child, fixture) for key, child in value.items()}
            if not fixture:
                if not self.metrics_permitted and 'view_count' in result:
                    result['view_count'] = None
                if not self.ranking_permitted:
                    for key, empty in (('score', None), ('coverage', 0), ('ranking', None)):
                        if key in result:
                            result[key] = empty
            return result
        return copy(payload)


def assert_read_allowed(discovery_store, policy, now, *, namespace=None):
    """Fail closed on any expired retained graph using bounded SQL results.

    EXISTS checks stay in SQLite; no provider rows/full lifecycle manifests are
    materialized in Python. Parents cover schedules, windows and candidates;
    all identifying copies with their own original acquisition time are also
    checked. The read check never extends those timestamps or requires secrets.
    """
    if namespace is not None:
        return _scoped_read(discovery_store, policy, now, namespace=namespace)
    current = utc(now)
    current_stamp, cutoff = stamp(current), stamp(current-policy.expire_after)
    terms, params = [], []
    tables={r[0] for r in discovery_store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, column in ACQUISITION_TIMES:
        if table not in tables:continue
        terms.append(f'SELECT EXISTS(SELECT 1 FROM {table} WHERE owner_id=? AND '
                     f'(NOT {_canonical_timestamp(column)} OR {column}<=? OR {column}>?))')
        params.extend((discovery_store.owner, cutoff, current_stamp))
        if table.startswith('sync_'):
            terms.append(f'SELECT EXISTS(SELECT 1 FROM {table} WHERE owner_id=? AND (NOT {_canonical_timestamp("expires_at")} OR expires_at<=?))')
            params.extend((discovery_store.owner,current_stamp))
    terms.append('SELECT EXISTS(SELECT 1 FROM content_items WHERE owner_id=? AND '
                 f'(NOT {_canonical_timestamp("expires_at")} OR expires_at<=?))')
    params.extend((discovery_store.owner, current_stamp))
    try:
        # UNION returns a bounded set of booleans, independent of cache size.
        expired = any(row[0] for row in discovery_store.db.execute(' UNION ALL '.join(terms), params))
        if expired:
            raise _unavailable()
        provider = any(discovery_store.db.execute(
            f"SELECT EXISTS(SELECT 1 FROM {table} WHERE owner_id=? AND provenance!='fixture')",
            (discovery_store.owner,)).fetchone()[0] for table in PROVENANCE_TABLES if table in tables)
        if 'sync_operations' in tables:provider|=_sync_operation_read(discovery_store.db,discovery_store.owner,cutoff,current_stamp,None)
    except sqlite3.DatabaseError:
        raise _unavailable() from None
    if provider and (_authority_reasons(policy, current) or 'discovery' not in policy.allowed_uses):
        raise _unavailable()
    metrics = 'metrics' in policy.allowed_uses
    ranking = metrics and 'ranking' in policy.allowed_uses
    return ReadAccess(provider, metrics, ranking)


def _scoped_connection(connection, owner, policy, now, namespace):
    from .provider_scope import scope_sql
    current, cutoff = stamp(utc(now)), stamp(utc(now)-policy.expire_after)
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    provider = False
    clocks = list(ACQUISITION_TIMES)
    if namespace == 'youtube':
        clocks = [(t, 'observed_at' if t in ('provider_accounts', 'source_bindings', 'processing_jobs', 'monitoring_runs') else c)
                  for t, c in clocks]
        clocks = [(t,'COALESCE(refreshed_at,acquired_at)' if t=='content_items' else c) for t,c in clocks]
        clocks += [('youtube_channels', 'observed_at'), ('youtube_video_details', 'observed_at'), ('youtube_upload_scans', 'started_at')]
    for table, column in clocks:
        if table not in tables:
            continue  # A checksummed v1/v2 backup can precede this provider's tables.
        scope, args = scope_sql(table, namespace)
        columns = {r[1] for r in connection.execute(f'PRAGMA table_info({table})')}
        if column not in columns and not (namespace=='youtube' and table=='content_items'):
            column = dict(ACQUISITION_TIMES).get(table, column)
        expired = (f'NOT {_canonical_timestamp(column)} OR {column}<=? OR {column}>?')
        params = (owner, *args, cutoff, current)
        if 'expires_at' in columns:
            expiry_test=f'(NOT {_canonical_timestamp("expires_at")} OR expires_at<=?)'
            if namespace!='youtube' and table!='content_items':
                expiry_test='(expires_at IS NOT NULL AND '+expiry_test+')'
            expired += ' OR '+expiry_test
            params += (current,)
        if table in ('content_items', 'content_source_observations', 'youtube_video_details'):
            blocked = _indexed_clock_expired(connection, owner, table, column, columns,
                scope, args, cutoff, current)
        else:
            blocked = connection.execute(f'SELECT EXISTS(SELECT 1 FROM {table} WHERE owner_id=? AND ({scope}) AND ({expired}))', params).fetchone()[0]
        if blocked:
            raise _unavailable()
        if table in PROVENANCE_TABLES:
            provider |= bool(connection.execute(f"SELECT EXISTS(SELECT 1 FROM {table} WHERE owner_id=? AND ({scope}) AND provenance!='fixture')", (owner, *args)).fetchone()[0])
    if 'sync_operations' in tables:provider|=_sync_operation_read(connection,owner,cutoff,current,namespace)
    if provider and (_authority_reasons(policy, utc(now)) or 'discovery' not in policy.allowed_uses):
        raise _unavailable()
    return provider


def _sync_operation_read(connection,owner,cutoff,current,namespace):
    from .provider_scope import scope_sql
    scope,args=scope_sql('sync_operations',namespace)
    acquired="json_extract(result,'$.acquired_at')";expires="json_extract(result,'$.expires_at')"
    if connection.execute(f"SELECT EXISTS(SELECT 1 FROM sync_operations WHERE owner_id=? AND kind LIKE 'sync:%' AND ({scope}) AND (NOT {_canonical_timestamp(acquired)} OR {acquired}<=? OR {acquired}>? OR NOT {_canonical_timestamp(expires)} OR {expires}<=?))",(owner,*args,cutoff,current,current)).fetchone()[0]:raise _unavailable()
    return bool(connection.execute(f"SELECT EXISTS(SELECT 1 FROM sync_operations WHERE owner_id=? AND ({scope}) AND json_extract(result,'$.provenance')='provider')",(owner,*args)).fetchone()[0])


def _indexed_clock_expired(connection, owner, table, column, columns, scope, scope_args, cutoff, current):
    """Probe invalid/range indexes before testing the provider of a matching row.

    Combining validity, age and expiry in one OR forced a scan of every valid
    row and its correlated provider lookup. Separate EXISTS probes retain the
    exact checks, including malformed clocks, while valid indexed graphs need
    only a few seeks. Older read-only backups safely use the same SQL without
    requiring or adding the newer indexes.
    """
    invalid = f'NOT {_canonical_timestamp(column)}'
    if 'expires_at' in columns:
        invalid += f' OR NOT {_canonical_timestamp("expires_at")}'
    probes = [(invalid, ()), (f'{column}<=?', (cutoff,)), (f'{column}>?', (current,))]
    if 'expires_at' in columns:
        probes.append(('expires_at<=?', (current,)))
    for predicate, values in probes:
        if connection.execute(f'SELECT EXISTS(SELECT 1 FROM {table} WHERE owner_id=? '
                f'AND ({predicate}) AND ({scope}))', (owner, *values, *scope_args)).fetchone()[0]:
            return True
    return False


def _scoped_read(store, policy, now, *, namespace):
    from pathlib import Path
    try:
        provider = _scoped_connection(store.db, store.owner, policy, now, namespace)
        backups = store.store.path.parent/'migration-backups'
        if backups.exists():
            if backups.is_symlink() or backups.is_junction():
                raise _unavailable()
            for path in backups.glob('*.sqlite3'):
                if path.is_symlink() or path.is_junction() or any(path.with_name(path.name+s).exists() for s in ('-wal', '-shm', '-journal')):
                    raise _unavailable()
                with sqlite3.connect(path.absolute().as_uri()+'?mode=ro&immutable=1', uri=True) as backup:
                    _scoped_connection(backup, store.owner, policy, now, namespace)
    except (sqlite3.DatabaseError, ValueError, TypeError, OSError):
        raise _unavailable() from None
    metrics = namespace != 'youtube' and 'metrics' in policy.allowed_uses
    return ReadAccess(provider, metrics, metrics and 'ranking' in policy.allowed_uses)
