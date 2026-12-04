"""Exact declarations/evidence only; free-form rights text is never interpreted."""
from uuid import UUID

from clipintel.discovery.models import utc
from clipintel.management.errors import ManagementError
from clipintel.management.service import ManagementService
from .models import AcquisitionRequest, GateDecision, StorageOwner


class AcquisitionPolicy:
    def __init__(self, store):
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.manager = ManagementService(store)

    def evaluate(self, request: AcquisitionRequest, now) -> GateDecision:
        current = utc(now)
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
            # Existing manual IDs are not provider clip_candidates. Provider
            # acquisition remains unavailable until its media lifecycle is proven.
            candidate = self.db.execute('SELECT * FROM manual_links WHERE owner_id=? AND id=?', (self.owner,str(request.candidate_id))).fetchone()
            if candidate is None or candidate['source_id'] != source_id:
                return GateDecision('FAIL', ('manual_source_binding_required',), revision=revision)
        if request.selection_id is not None:
            selection = self.db.execute('SELECT 1 FROM manual_segments WHERE owner_id=? AND id=? AND link_id=?',
                                        (self.owner,str(request.selection_id),str(request.candidate_id))).fetchone()
            if selection is None:
                return GateDecision('FAIL', ('selection_unavailable',), revision=revision)
        evidence = []
        for kind, scope, selected in (
            ('acquisition',request.acquisition_scope,request.acquisition_evidence_id),
            ('usage',request.usage_scope,request.usage_evidence_id),
        ):
            # Empty method/scope on a later DENIED/UNKNOWN record is an
            # applicable source-wide restriction, never an unrelated grant.
            rows = self.db.execute("SELECT * FROM permission_evidence WHERE owner_id=? AND source_id=? AND kind=? AND (mechanism=? OR mechanism='') AND (scope=? OR scope='') ORDER BY revision DESC,rowid DESC LIMIT 1",
                                   (self.owner,source_id,kind,request.mechanism,scope)).fetchone()
            if rows is not None and rows['status'] == 'DENIED':
                return GateDecision('FAIL',(kind+'_not_verified',),revision=revision)
            if rows is None or selected is None or rows['id'] != str(selected):
                return GateDecision('UNKNOWN',(kind+'_binding_required',),revision=revision)
            try:
                if utc(rows['checked_at']) > current or rows['expires_at'] and utc(rows['expires_at']) <= current or rows['revoked_at'] and utc(rows['revoked_at']) <= current:
                    return GateDecision('UNKNOWN',(kind+'_evidence_not_current',),revision=revision)
            except (ValueError,TypeError,AttributeError):
                return GateDecision('UNKNOWN',(kind+'_evidence_invalid',),revision=revision)
            if rows['status'] != 'VERIFIED' or not rows['evidence_reference']:
                return GateDecision('FAIL' if rows['status']=='DENIED' else 'UNKNOWN',(kind+'_not_verified',),revision=revision)
            evidence.append(rows['id'])
        # This is a point-in-time decision, never a reusable write grant. The
        # acquisition/finalization caller must still hold its transaction/fence.
        latest = self.manager.get('sources',source_id)
        if latest['revision'] != revision or not latest['effective_enabled']:
            return GateDecision('FAIL',('source_changed_during_check',),revision=latest['revision'])
        return GateDecision('PASS',(),tuple(evidence),revision)


class StorageOwnerResolver:
    def __init__(self, store):
        self.store, self.db, self.owner = store, store.conn, store.owner_id
        self.manager = ManagementService(store)

    def resolve(self, source_id, *, primary_kind=None, primary_id=None) -> StorageOwner:
        source = self.manager.get('sources',str(UUID(str(source_id))))
        if not source['effective_enabled']:
            raise ValueError('Storage source is unavailable')
        creators = self.db.execute('SELECT c.* FROM creators c JOIN source_creators x ON x.owner_id=c.owner_id AND x.creator_id=c.id WHERE x.owner_id=? AND x.source_id=? AND x.active=1 AND x.valid_to IS NULL AND c.active=1 AND c.deactivated_at IS NULL ORDER BY c.id',(self.owner,source['id'])).fetchall()
        groups = self.db.execute('SELECT g.* FROM groups g JOIN source_groups x ON x.owner_id=g.owner_id AND x.group_id=g.id WHERE x.owner_id=? AND x.source_id=? AND x.active=1 AND x.valid_to IS NULL AND g.active=1 AND g.deactivated_at IS NULL ORDER BY g.id',(self.owner,source['id'])).fetchall()
        options = {}
        if source['ownership'] == 'group-owned':
            options.update({('group',r['id']):r['storage_label'] for r in groups})
        else:
            for creator in creators:
                group_id = creator['primary_storage_group_id']
                if group_id:
                    row = self.db.execute('SELECT g.* FROM groups g JOIN group_memberships m ON m.owner_id=g.owner_id AND m.group_id=g.id WHERE g.owner_id=? AND g.id=? AND m.creator_id=? AND m.active=1 AND m.valid_to IS NULL AND g.active=1 AND g.deactivated_at IS NULL',(self.owner,group_id,creator['id'])).fetchone()
                    if row is None:
                        raise ValueError('Primary storage membership is unavailable')
                    options['group',row['id']] = row['storage_label']
                else:
                    options['creator',creator['id']] = creator['storage_label']
            if not creators:
                options.update({('group',r['id']):r['storage_label'] for r in groups})
        if primary_kind is not None or primary_id is not None:
            key = (primary_kind,str(primary_id))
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
            labels,attribution_kind = (options[key],),'group'
        return StorageOwner(key[0],key[1],options[key],labels,attribution_kind)
