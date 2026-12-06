"""Exact declarations/evidence only; free-form rights text is never interpreted."""
import json
from pathlib import Path
from uuid import UUID

from clipintel.discovery.models import utc
from clipintel.management.errors import ManagementError
from clipintel.management.service import ManagementService
from clipintel.storage.paths import verify_directory_handle
from .models import AcquisitionRequest, GateDecision, StorageOwner


class AcquisitionPolicy:
    def __init__(self, store):
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.manager = ManagementService(store)

    def _evaluate_evidence_table(self, table, subject_col, subject_id, request, current, revision):
        evidence = []
        unknown_reason = None
        for kind, scope, selected in (
            ('acquisition', request.acquisition_scope, request.acquisition_evidence_id),
            ('usage', request.usage_scope, request.usage_evidence_id),
        ):
            # Empty method/scope on a later DENIED/UNKNOWN record is an
            # applicable subject-wide restriction, NEVER a wildcard VERIFIED grant.
            row = self.db.execute(
                f"SELECT * FROM {table} WHERE owner_id=? AND {subject_col}=? AND kind=? "
                f"AND (mechanism=? OR mechanism='') AND (scope=? OR scope='') "
                f"ORDER BY revision DESC,rowid DESC LIMIT 1",
                (self.owner, subject_id, kind, request.mechanism, scope),
            ).fetchone()
            if row is not None and row['status'] == 'DENIED':
                return None, GateDecision('FAIL', (kind + '_not_verified',), revision=revision)
            if row is None or selected is None or row['id'] != str(selected):
                unknown_reason = unknown_reason or (kind + '_binding_required')
                continue
            try:
                if (
                    utc(row['checked_at']) > current
                    or row['expires_at'] and utc(row['expires_at']) <= current
                    or row['revoked_at'] and utc(row['revoked_at']) <= current
                ):
                    unknown_reason = unknown_reason or (kind + '_evidence_not_current')
                    continue
            except (ValueError, TypeError, AttributeError):
                unknown_reason = unknown_reason or (kind + '_evidence_invalid')
                continue
            if (
                row['status'] != 'VERIFIED'
                or row['mechanism'] != request.mechanism
                or row['scope'] != scope
                or not row['evidence_reference']
            ):
                unknown_reason = unknown_reason or (kind + '_not_verified')
                continue
            evidence.append(row['id'])
        if unknown_reason is not None:
            return None, GateDecision('UNKNOWN', (unknown_reason,), revision=revision)
        return tuple(evidence), None

    def _evaluate_local_profile(self, request: AcquisitionRequest, current) -> GateDecision:
        profile_id = str(request.local_profile_id)
        profile = self.db.execute(
            'SELECT * FROM local_import_profiles WHERE owner_id=? AND id=?',
            (self.owner, profile_id),
        ).fetchone()
        if profile is None:
            return GateDecision('FAIL', ('profile_unavailable',))
        revision = profile['revision']
        if revision != request.expected_revision:
            return GateDecision('FAIL', ('profile_revision_changed',), revision=revision)
        if not profile['active'] or profile['deactivated_at'] is not None:
            return GateDecision('FAIL', ('profile_paused',), revision=revision)
        try:
            verify_directory_handle(Path(profile['import_root_path']), expected_identity=profile['import_root_identity'])
        except ValueError:
            return GateDecision('FAIL', ('import_root_unavailable',), revision=revision)
        resolver = StorageOwnerResolver(self.store)
        try:
            resolver.resolve_local_profile(profile_id)
        except ValueError:
            return GateDecision('FAIL', ('profile_owner_unavailable',), revision=revision)
        if request.candidate_id is not None:
            if self.db.execute('SELECT 1 FROM clip_candidates WHERE owner_id=? AND id=?', (self.owner, str(request.candidate_id))).fetchone():
                return GateDecision('FAIL', ('provider_media_lifecycle_unimplemented',), revision=revision)
            candidate = self.db.execute('SELECT id,source_id FROM manual_links WHERE owner_id=? AND id=?', (self.owner, str(request.candidate_id))).fetchone()
            if candidate is None:
                return GateDecision('FAIL', ('manual_link_unavailable',), revision=revision)
            if candidate['source_id'] is not None:
                return GateDecision('FAIL', ('source_bound_link_requires_source_policy',), revision=revision)
        if request.selection_id is not None:
            selection = self.db.execute(
                'SELECT 1 FROM manual_segments WHERE owner_id=? AND id=? AND link_id=?',
                (self.owner, str(request.selection_id), str(request.candidate_id)),
            ).fetchone()
            if selection is None:
                return GateDecision('FAIL', ('selection_unavailable',), revision=revision)
        evidence, denied = self._evaluate_evidence_table(
            'local_profile_evidence', 'profile_id', profile_id, request, current, revision
        )
        if denied is not None:
            return denied
        latest = self.db.execute(
            'SELECT revision,active,deactivated_at,import_root_path,import_root_identity FROM local_import_profiles WHERE owner_id=? AND id=?',
            (self.owner, profile_id),
        ).fetchone()
        if latest is None or latest['revision'] != revision or not latest['active'] or latest['deactivated_at'] is not None:
            return GateDecision('FAIL', ('profile_changed_during_check',), revision=latest['revision'] if latest else None)
        try:
            verify_directory_handle(Path(latest['import_root_path']), expected_identity=latest['import_root_identity'])
            resolver.resolve_local_profile(profile_id)
        except ValueError:
            return GateDecision('FAIL', ('profile_changed_during_check',), revision=revision)
        return GateDecision('PASS', (), evidence, revision)

    def evaluate(self, request: AcquisitionRequest, now) -> GateDecision:
        current = utc(now)
        if request.local_profile_id is not None:
            return self._evaluate_local_profile(request, current)
        source_id = str(request.source_id)
        try:
            source = self.manager.get('sources', source_id)
        except ManagementError:
            return GateDecision('FAIL', ('source_unavailable',))
        revision = source['revision']
        if revision != request.expected_revision:
            return GateDecision('FAIL', ('source_revision_changed',), revision=revision)
        if not source['effective_enabled']:
            return GateDecision('FAIL', ('source_paused',), revision=revision)
        if request.candidate_id is not None:
            # Provider clip_candidates remain explicitly blocked until a dedicated
            # provider-media lifecycle/erasure contract is implemented and proven.
            if self.db.execute('SELECT 1 FROM clip_candidates WHERE owner_id=? AND id=?', (self.owner, str(request.candidate_id))).fetchone():
                return GateDecision('FAIL', ('provider_media_lifecycle_unimplemented',), revision=revision)
            candidate = self.db.execute('SELECT * FROM manual_links WHERE owner_id=? AND id=?', (self.owner, str(request.candidate_id))).fetchone()
            if candidate is None or candidate['source_id'] != source_id:
                return GateDecision('FAIL', ('manual_source_binding_required',), revision=revision)
        if request.selection_id is not None:
            selection = self.db.execute(
                'SELECT 1 FROM manual_segments WHERE owner_id=? AND id=? AND link_id=?',
                (self.owner, str(request.selection_id), str(request.candidate_id)),
            ).fetchone()
            if selection is None:
                return GateDecision('FAIL', ('selection_unavailable',), revision=revision)
        evidence, denied = self._evaluate_evidence_table(
            'permission_evidence', 'source_id', source_id, request, current, revision
        )
        if denied is not None:
            return denied
        # Point-in-time decision, never a reusable write grant. The caller still
        # holds its transaction/journal/filesystem fences at finalization.
        try:
            latest = self.manager.get('sources', source_id)
        except ManagementError:
            return GateDecision('FAIL', ('source_changed_during_check',))
        if latest['revision'] != revision or not latest['effective_enabled']:
            return GateDecision('FAIL', ('source_changed_during_check',), revision=latest['revision'])
        return GateDecision('PASS', (), evidence, revision)


class StorageOwnerResolver:
    def __init__(self, store):
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.manager = ManagementService(store)

    def resolve(self, source_id, *, primary_kind=None, primary_id=None) -> StorageOwner:
        source = self.manager.get('sources', str(UUID(str(source_id))))
        if not source['effective_enabled']:
            raise ValueError('Storage source is unavailable')
        creators = self.db.execute(
            'SELECT c.* FROM creators c JOIN source_creators x ON x.owner_id=c.owner_id AND x.creator_id=c.id '
            'WHERE x.owner_id=? AND x.source_id=? AND x.active=1 AND x.valid_to IS NULL AND c.active=1 AND c.deactivated_at IS NULL ORDER BY c.id',
            (self.owner, source['id']),
        ).fetchall()
        groups = self.db.execute(
            'SELECT g.* FROM groups g JOIN source_groups x ON x.owner_id=g.owner_id AND x.group_id=g.id '
            'WHERE x.owner_id=? AND x.source_id=? AND x.active=1 AND x.valid_to IS NULL AND g.active=1 AND g.deactivated_at IS NULL ORDER BY g.id',
            (self.owner, source['id']),
        ).fetchall()
        options = {}
        if source['ownership'] == 'group-owned':
            options.update({('group', r['id']): r['storage_label'] for r in groups})
        else:
            for creator in creators:
                group_id = creator['primary_storage_group_id']
                if group_id:
                    row = self.db.execute(
                        'SELECT g.* FROM groups g JOIN group_memberships m ON m.owner_id=g.owner_id AND m.group_id=g.id '
                        'WHERE g.owner_id=? AND g.id=? AND m.creator_id=? AND m.active=1 AND m.valid_to IS NULL AND g.active=1 AND g.deactivated_at IS NULL',
                        (self.owner, group_id, creator['id']),
                    ).fetchone()
                    if row is None:
                        raise ValueError('Primary storage membership is unavailable')
                    options['group', row['id']] = row['storage_label']
                else:
                    options['creator', creator['id']] = creator['storage_label']
            if not creators:
                options.update({('group', r['id']): r['storage_label'] for r in groups})
        if primary_kind is not None or primary_id is not None:
            key = (primary_kind, str(primary_id))
            if key not in options:
                raise ValueError('Explicit storage owner is unavailable')
        elif len(options) == 1:
            key = next(iter(options))
        else:
            raise ValueError('Storage ownership is ambiguous; choose an associated primary owner')
        labels = tuple(r['storage_label'] for r in creators)
        attribution_kind = 'creator'
        if not labels and key[0] == 'group':
            # A group account is itself the known author; never invent a person
            # or require unrelated creator links merely to name its footage.
            labels, attribution_kind = (options[key],), 'group'
        return StorageOwner(key[0], key[1], options[key], labels, attribution_kind)

    def resolve_local_profile(self, profile_id) -> StorageOwner:
        profile = self.db.execute(
            'SELECT * FROM local_import_profiles WHERE owner_id=? AND id=?',
            (self.owner, str(UUID(str(profile_id)))),
        ).fetchone()
        if profile is None or not profile['active'] or profile['deactivated_at'] is not None:
            raise ValueError('Local import profile is unavailable')
        entity_kind, entity_id = profile['entity_kind'], profile['entity_id']
        if entity_kind == 'group':
            owner_row = self.db.execute(
                'SELECT id,storage_label FROM groups WHERE owner_id=? AND id=? AND active=1 AND deactivated_at IS NULL',
                (self.owner, entity_id),
            ).fetchone()
            if owner_row is None:
                raise ValueError('Configured storage group is unavailable')
            resolved_kind, resolved_id, resolved_label = 'group', entity_id, owner_row['storage_label']
        else:
            creator_row = self.db.execute(
                'SELECT id,storage_label,primary_storage_group_id FROM creators '
                'WHERE owner_id=? AND id=? AND active=1 AND deactivated_at IS NULL',
                (self.owner, entity_id),
            ).fetchone()
            if creator_row is None:
                raise ValueError('Configured storage creator is unavailable')
            # Preserve group-folder hierarchy if this creator has a primary storage group!
            if creator_row['primary_storage_group_id']:
                grp = self.db.execute(
                    'SELECT g.id,g.storage_label FROM groups g JOIN group_memberships m ON m.owner_id=g.owner_id AND m.group_id=g.id '
                    'WHERE g.owner_id=? AND g.id=? AND m.creator_id=? AND m.active=1 AND m.valid_to IS NULL AND g.active=1 AND g.deactivated_at IS NULL',
                    (self.owner, creator_row['primary_storage_group_id'], entity_id),
                ).fetchone()
                if grp is None:
                    raise ValueError('Primary storage membership is unavailable')
                resolved_kind, resolved_id, resolved_label = 'group', grp['id'], grp['storage_label']
            else:
                resolved_kind, resolved_id, resolved_label = 'creator', entity_id, creator_row['storage_label']

        creator_ids = json.loads(profile['creator_ids'] or '[]')
        if profile['attribution_kind'] == 'group':
            if entity_kind != 'group':
                raise ValueError('Group attribution requires a group storage owner')
            return StorageOwner(resolved_kind, resolved_id, resolved_label, (resolved_label,), 'group')
        if not creator_ids and entity_kind == 'creator':
            creator_ids = [entity_id]
        if not creator_ids:
            raise ValueError('Verified creator attribution is required for creator-attributed profiles')
        labels = []
        for cid in sorted(set(creator_ids)):
            crow = self.db.execute(
                'SELECT storage_label FROM creators WHERE owner_id=? AND id=? AND active=1 AND deactivated_at IS NULL',
                (self.owner, str(UUID(str(cid)))),
            ).fetchone()
            if crow is None:
                raise ValueError('Attributed creator is unavailable')
            labels.append(crow['storage_label'])
        return StorageOwner(resolved_kind, resolved_id, resolved_label, tuple(labels), 'creator')
