"""Previewed, owner-scoped provider erasure and read-only backup validation."""
from dataclasses import asdict
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import uuid4
from clipintel.management.errors import ManagementError
from .models import stamp, utc
from .retention import (ErasureAuthorization, ProviderRecord, authorize_erasure,
                        check_restore, preview_expiry)


# Children precede parents; deferred checks also cover self-referencing windows.
TABLES = ('sync_aliases','sync_inbox','sync_cursors','sync_operations','sync_authorities',
          'manual_content_references', 'youtube_video_details', 'youtube_upload_scans', 'youtube_channels',
          'ranking_results', 'metric_snapshots', 'content_source_observations',
          'clip_candidates', 'content_items', 'discovery_windows', 'monitoring_runs',
          'processing_jobs', 'discovery_schedules', 'source_bindings', 'provider_accounts')
OPTIONAL_TABLES = frozenset(('manual_content_references', 'youtube_video_details', 'youtube_upload_scans', 'youtube_channels','sync_aliases','sync_inbox','sync_cursors','sync_operations','sync_authorities'))
DEFAULT_STATES = {'discovery_state': 'discovered', 'acquisition_state': 'link-only',
    'screening_state': 'not-evaluated', 'review_state': 'not-started',
    'render_state': 'not-started', 'publication_state': 'not-started',
    'official_outcome': 'not-evaluated', 'revision': 1}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


class DiscoveryLifecycle:
    def __init__(self, discovery_store, policy, previews=None, *, namespace=None):
        self.discovery = discovery_store
        self.store, self.db, self.owner = discovery_store.store, discovery_store.db, discovery_store.owner
        self.policy = policy
        self.namespace = namespace
        self.previews = previews if previews is not None else {}

    def _collect(self, connection):
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables.intersection(TABLES):
            return {}
        if not (set(TABLES)-OPTIONAL_TABLES).issubset(tables):
            raise ManagementError(409, 'retention_schema', 'Provider schema is incomplete; lifecycle operation refused.')
        nodes, indexes = {}, {}
        for table in TABLES:
            indexes[table] = {}
            if table not in tables:
                continue
            from .provider_scope import scope_sql
            scope, args = scope_sql(table, self.namespace)
            for raw in connection.execute(f'SELECT rowid AS _retention_rowid,* FROM {table} WHERE owner_id=? AND ({scope})', (self.owner, *args)):
                row = dict(raw)
                key = f'{table}:{row["_retention_rowid"]}'
                nodes[key] = {'table': table, 'rowid': row['_retention_rowid'], 'row': row, 'references': []}
                if 'id' in row:
                    indexes[table][row['id']] = key
                if table=='sync_cursors':indexes[table][row['scope_id']]=key
        try:
            for key, node in nodes.items():
                table, row = node['table'], node['row']
                links = {'account_id': 'provider_accounts', 'job_id': 'processing_jobs',
                         'content_id': 'content_items', 'binding_id': 'source_bindings',
                         'run_id': 'monitoring_runs', 'candidate_id': 'clip_candidates',
                         'parent_id': 'discovery_windows'}
                for column, parent in links.items():
                    if row.get(column) is not None:
                        node['references'].append(indexes[parent][row[column]])
                if table=='sync_inbox':node['references'].append(indexes['sync_cursors'][row['scope_id']])
                if table=='sync_operations':
                    metadata=json.loads(row['result'])
                    if row['kind']=='authority':
                        account_id=metadata['request']['account_id']
                        node['references'].append(indexes['provider_accounts'][account_id])
                        account=nodes[indexes['provider_accounts'][account_id]]['row']
                        acquired=account['observed_at'] if self.namespace=='youtube' else account['checked_at']
                    else:
                        for account_id in metadata['account_ids']:
                            if account_id in indexes['provider_accounts']:node['references'].append(indexes['provider_accounts'][account_id])
                        acquired=metadata['acquired_at']
                        row['expires_at']=metadata['expires_at']
                elif table in ('sync_cursors','sync_inbox','sync_aliases'):
                    acquired=row['acquired_at']
                elif self.namespace == 'youtube' and table in ('provider_accounts','source_bindings','processing_jobs','monitoring_runs'):
                    acquired = row['observed_at']
                elif table in ('youtube_video_details', 'youtube_channels'):
                    acquired = row['observed_at']
                elif table == 'youtube_upload_scans':
                    acquired = row['started_at']
                elif table == 'manual_content_references':
                    acquired = nodes[indexes['content_items'][row['content_id']]]['row']['acquired_at']
                elif table == 'provider_accounts':
                    acquired = row['checked_at']
                elif table == 'source_bindings':
                    acquired = row['valid_from']
                elif table == 'processing_jobs':
                    acquired = row['created_at']
                elif table == 'monitoring_runs':
                    acquired = row['started_at']
                elif table == 'content_items':
                    acquired = (row.get('refreshed_at') or row['acquired_at']) if self.namespace=='youtube' else row['acquired_at']
                elif table in ('content_source_observations', 'metric_snapshots'):
                    acquired = row['observed_at']
                elif table == 'ranking_results':
                    acquired = row['evaluated_at']
                elif table == 'clip_candidates':
                    acquired = nodes[indexes['content_items'][row['content_id']]]['row']['acquired_at']
                elif table == 'discovery_windows':
                    acquired = nodes[indexes['processing_jobs'][row['job_id']]]['row']['created_at']
                else:
                    account = nodes[indexes['provider_accounts'][row['account_id']]]['row']
                    acquired = account['observed_at'] if self.namespace=='youtube' else account['checked_at']
                node['record'] = ProviderRecord(key, utc(acquired), kind=table,
                    expires_at=utc(row['expires_at']) if row.get('expires_at') else None)
                node['hash'] = _digest(row)
        except (KeyError, ValueError, TypeError):
            raise ManagementError(409, 'retention_manifest', 'Provider timestamps or relationships are invalid; operation refused.') from None
        return nodes

    def _snapshot(self, connection, now):
        nodes = self._collect(connection)
        policy_preview = preview_expiry((node['record'] for node in nodes.values()), self.policy, utc(now))
        selected = set(policy_preview.record_ids)
        # Removing an expired parent must also erase its dependent provider copies.
        while True:
            children = {key for key, node in nodes.items() if set(node['references']).intersection(selected)}
            expanded = selected | children
            if expanded == selected:
                break
            selected = expanded
        affected = {key: nodes[key] for key in sorted(selected)}
        counts = {}
        for node in affected.values():
            counts[node['table']] = counts.get(node['table'], 0) + 1
        return {'nodes': nodes, 'affected': affected, 'counts': counts,
                'rows_digest': _digest([(key, node['hash']) for key, node in affected.items()])}

    @staticmethod
    def _safe_path(path):
        path = Path(path).absolute()
        if any(part.is_symlink() or part.is_junction() for part in (path, *path.parents)):
            raise ManagementError(409, 'retention_backup_path', 'Backup paths cannot contain links or junctions.')
        return path

    def _read_backup(self, path, now):
        path = self._safe_path(path)
        if not path.is_file():
            raise ManagementError(409, 'retention_backup_missing', 'Known backup is unavailable; operation refused.')
        sidecars = tuple(path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal'))
        if any(candidate.exists() or candidate.is_symlink() or candidate.is_junction() for candidate in sidecars):
            raise ManagementError(409, 'retention_backup_sidecar', 'Backup has SQLite sidecar files; a complete checkpointed backup is required.')
        before = path.stat()
        try:
            with sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute('PRAGMA query_only=ON')
                snapshot = self._snapshot(connection, now)
                has_accounts=connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_accounts'").fetchone()
                namespaces=sorted(row[0] for row in connection.execute('SELECT DISTINCT adapter_namespace FROM provider_accounts')) if has_accounts else []
        except sqlite3.DatabaseError:
            raise ManagementError(409, 'retention_backup_invalid', 'Known backup cannot be safely inspected.') from None
        with path.open('rb') as stream:
            checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
        after = path.stat()
        if any(candidate.exists() or candidate.is_symlink() or candidate.is_junction() for candidate in sidecars):
            raise ManagementError(409, 'retention_backup_sidecar', 'Backup sidecars appeared during inspection; operation refused.')
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ManagementError(409, 'retention_backup_changed', 'Known backup changed during inspection.')
        manifest = {'name': path.name, 'size_bytes': after.st_size, 'sha256': checksum,
                    'counts': snapshot['counts'], 'provider_records': len(snapshot['nodes']),
                    'requires_separate_erasure': bool(snapshot['affected']), 'provider_namespaces':namespaces}
        return manifest, snapshot

    def _backups(self, now):
        directory = self._safe_path(self.store.path.parent / 'migration-backups')
        if not directory.exists():
            return []
        if not directory.is_dir():
            raise ManagementError(409, 'retention_backup_path', 'Known backup location is not a directory.')
        return [self._read_backup(path, now)[0] for path in sorted(directory.glob('*.sqlite3'))]

    def _manifest(self, now):
        snapshot = self._snapshot(self.db, now)
        backups = self._backups(now)
        digest = _digest({'owner': self.owner, 'policy': asdict(self.policy),
                          'rows': snapshot['rows_digest'], 'backups': backups})
        return snapshot, backups, digest

    def preview(self, now):
        current = utc(now)
        # Expired tokens are discarded in memory only; no provider rows/files are deleted.
        for key, value in list(self.previews.items()):
            if value['expires_at'] <= current:
                self.previews.pop(key, None)
        if len(self.previews) >= 4:
            raise ManagementError(429, 'retention_previews', 'At most four lifecycle previews can await confirmation.')
        snapshot, backups, digest = self._manifest(current)
        preview_id, expires = str(uuid4()), current + timedelta(minutes=15)
        # Include the dependency closure in the confirmation contract, not only age-selected rows.
        from .retention import ErasurePreview
        erasure = ErasurePreview(tuple(snapshot['affected']), snapshot['counts'], digest,
                                 len(snapshot['affected']), current, self.policy.version)
        self.previews[preview_id] = {'owner': self.owner, 'digest': digest, 'expires_at': expires,
                                    'erasure': erasure}
        return {'preview_id': preview_id, 'digest': digest, 'record_ids': list(snapshot['affected']),
                'counts': snapshot['counts'], 'backups': backups, 'expires_at': stamp(expires)}

    def apply(self, preview_id, digest, authorization, now):
        current = utc(now)
        saved = self.previews.get(preview_id)
        if not saved or saved['owner'] != self.owner or saved['expires_at'] <= current:
            raise ManagementError(409, 'retention_preview_expired', 'Create a fresh lifecycle preview before confirming.')
        if digest != saved['digest']:
            raise ManagementError(409, 'retention_preview_changed', 'The lifecycle preview digest does not match.')
        if isinstance(authorization, dict):
            authorization = dict(authorization)
            if authorization.get('approved_at') is not None:
                authorization['approved_at'] = utc(authorization['approved_at'])
            authorization = ErasureAuthorization(**authorization)
        if not isinstance(authorization, ErasureAuthorization) or not authorize_erasure(saved['erasure'], authorization, current).allowed:
            raise ManagementError(403, 'retention_authorization', 'Explicit approval for this current erasure preview is required.')
        with self.store.transaction():
            snapshot, backups, current_digest = self._manifest(current)
            if current_digest != digest:
                raise ManagementError(409, 'retention_preview_changed', 'Provider rows or backups changed after preview; review again.')
            if any(backup['requires_separate_erasure'] for backup in backups):
                raise ManagementError(409, 'retention_backup_authorization', 'A provider backup also requires a separately authorized backup-erasure lifecycle; no rows or files were deleted.')
            for node in snapshot['affected'].values():
                if node['table'] == 'clip_candidates' and any(node['row'][key] != value for key, value in DEFAULT_STATES.items()):
                    raise ManagementError(409, 'retention_user_state', 'Provider erasure would affect human workflow state; a provider-free preservation decision is required first.')
            self.db.execute('PRAGMA defer_foreign_keys=ON')
            for table in TABLES:
                rowids = [node['rowid'] for node in snapshot['affected'].values() if node['table'] == table]
                for index in range(0, len(rowids), 500):
                    batch = rowids[index:index + 500]
                    marks = ','.join('?' for _ in batch)
                    self.db.execute(f'DELETE FROM {table} WHERE owner_id=? AND rowid IN ({marks})', (self.owner, *batch))
            if self._backups(current) != backups:
                raise ManagementError(409, 'retention_backup_changed', 'Known backups changed during erasure; database changes rolled back.')
        self.previews.pop(preview_id, None)
        return snapshot['counts']

    def check_backup_restore(self, path, now):
        """Inspect an actual backup read-only before any caller exposes/restores it."""
        manifest, snapshot = self._read_backup(path, now)
        from .youtube_policy import YouTubeCachePolicy
        from .retention import RestoreDecision
        represented=self.namespace or ('youtube' if isinstance(self.policy,YouTubeCachePolicy) else 'twitch')
        if set(manifest['provider_namespaces'])-{represented}:
            # A provider-specific policy cannot authorize restoring other scopes
            # present anywhere in the physical SQLite copy (including other owners).
            return RestoreDecision(False,('snapshot_requires_all_provider_policies',),())
        return check_restore(self.policy, (node['record'] for node in snapshot['nodes'].values()), utc(now))
