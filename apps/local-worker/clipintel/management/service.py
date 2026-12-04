"""One owner-scoped service owns validation, revisions and relationship history."""
from datetime import datetime, timezone
import json
import sqlite3
from uuid import UUID, uuid4
from pydantic import ValidationError
from .models import MODELS, PermissionEvidenceInput
from .errors import ManagementError
from .labels import safe_label, label_key, date_folder
from clipintel.adapters.url_rules import normalize_url


def now():
    return datetime.now(timezone.utc).isoformat()


def validate(kind, data):
    try:
        model = MODELS[kind] if kind in MODELS else PermissionEvidenceInput
        result = model.model_validate(data).model_dump(mode='json')
        if kind == 'sources':
            result['url'] = normalize_url(result['url'])
        return result
    except ValidationError as err:
        # Pydantic's normal errors contain original inputs; never return them.
        fields = sorted({str(e['loc'][0]) if e['loc'] else 'record' for e in err.errors()})
        raise ManagementError(422,'validation','Check the highlighted fields.',fields) from None


class ManagementService:
    def __init__(self, store):
        self.store, self.db, self.owner = store, store.conn, store.owner_id

    def _kind(self, kind):
        if kind not in MODELS:
            raise ManagementError(404,'not_found','Unknown collection.')
        return kind

    def _row(self, kind, entity_id):
        kind = self._kind(kind)
        try:
            if not isinstance(entity_id,str):
                raise ValueError()
            entity_id = str(UUID(entity_id))
        except ValueError:
            raise ManagementError(422,'identifier','Use a valid record UUID.') from None
        row = self.db.execute(f'SELECT * FROM {kind} WHERE owner_id=? AND id=?',(self.owner,entity_id)).fetchone()
        if row is None:
            raise ManagementError(404,'not_found','Record not found for this owner.')
        return dict(row)

    def _reference(self, kind, entity_id):
        try:
            row = self._row(kind,entity_id)
        except ManagementError:
            raise ManagementError(403,'foreign_reference','Reference is unavailable to this owner.') from None
        if row['deactivated_at']:
            raise ManagementError(422,'inactive_reference','Reactivate the referenced record first.')
        return row

    def _expect(self, row, revision):
        if type(revision) is not int or row['revision'] != revision:
            raise ManagementError(409,'revision_conflict','This record changed. Reload and review before saving.')

    def _audit(self, kind, entity_id, revision, action, fields):
        self.db.execute('INSERT INTO audit_logs(id,owner_id,entity_kind,entity_id,revision,action,changed_fields) VALUES(?,?,?,?,?,?,?)',
                        (str(uuid4()),self.owner,kind,entity_id,revision,action,json.dumps(sorted(fields))))
        from clipintel.synchronization.capture import mark_configuration_changed
        mark_configuration_changed(self.store,kind,entity_id)

    def _touch(self, kind, row, action, fields):
        self.db.execute(f'UPDATE {kind} SET revision=revision+1,updated_at=? WHERE owner_id=? AND id=?', (now(),self.owner,row['id']))
        self._audit(kind,row['id'],row['revision']+1,action,fields)

    def _label(self, kind, entity_id, name):
        label = safe_label(name)
        if self.db.execute('SELECT 1 FROM storage_labels WHERE owner_id=? AND normalized_key=?',(self.owner,label_key(label))).fetchone():
            label += '_' + entity_id
        self.db.execute('INSERT INTO storage_labels VALUES(?,?,?,?,?)',(self.owner,kind,entity_id,label,label_key(label)))
        return label

    def _links(self, table, parent_field, parent_id, target_field, ids):
        existing = {row[target_field]:dict(row) for row in self.db.execute(f'SELECT * FROM {table} WHERE owner_id=? AND {parent_field}=? AND valid_to IS NULL',(self.owner,parent_id))}
        for target in existing.keys() - set(ids):
            self.db.execute(f'UPDATE {table} SET valid_to=?,active=0,revision=revision+1 WHERE id=?',(now(),existing[target]['id']))
        for target in set(ids) - existing.keys():
            self.db.execute(f'INSERT INTO {table}(id,owner_id,{parent_field},{target_field}) VALUES(?,?,?,?)',(str(uuid4()),self.owner,parent_id,target))

    def _relations(self, kind, data, current=None, restoring=False):
        data = dict(data)
        current = current or {}
        groups = list(dict.fromkeys(data.pop('group_ids',[])))
        creators = list(dict.fromkeys(data.pop('creator_ids',[])))
        for group in groups:
            (self._row if restoring or group in current.get('group_ids',[]) else self._reference)('groups',group)
        for creator in creators:
            (self._row if restoring or creator in current.get('creator_ids',[]) else self._reference)('creators',creator)
        if kind == 'creators':
            primary = data.get('primary_storage_group_id')
            if primary and primary not in groups:
                raise ManagementError(422,'primary_group','Primary storage group must be a current membership.', ['primary_storage_group_id'])
            if len(groups)>1 and not primary:
                raise ManagementError(422,'primary_group','Choose a primary storage group.', ['primary_storage_group_id'])
            if len(groups)==1 and not primary:
                data['primary_storage_group_id'] = groups[0]
            data['aliases'] = json.dumps(data['aliases'],ensure_ascii=False)
        if kind == 'sources':
            (self._row if restoring or data['platform_id']==current.get('platform_id') else self._reference)('platforms',data['platform_id'])
        return data,groups,creators

    def _apply_links(self, kind, entity_id, groups, creators):
        if kind == 'creators':
            self._links('group_memberships','creator_id',entity_id,'group_id',groups)
        elif kind == 'sources':
            self._links('source_groups','source_id',entity_id,'group_id',groups)
            self._links('source_creators','source_id',entity_id,'creator_id',creators)

    def create(self, kind, data, *, entity_id=None, storage_label=None, _restoring=False):
        self._kind(kind)
        clean = validate(kind,data)
        entity_id = entity_id or str(uuid4())
        with self.store.transaction():
            values, groups, creators = self._relations(kind,clean,restoring=_restoring)
            if kind == 'sources' and not groups and not creators and not _restoring:
                raise ManagementError(422,'association_required','Link at least one creator or group.', ['creator_ids','group_ids'])
            if kind in ('groups','creators'):
                # Internal import preserves labels; ordinary CRUD cannot edit them.
                if storage_label is not None:
                    if not isinstance(storage_label,str) or safe_label(storage_label,max_length=102)!=storage_label:
                        raise ManagementError(422,'storage_label','Invalid stable storage label.')
                    self.db.execute('INSERT INTO storage_labels VALUES(?,?,?,?,?)',(self.owner,kind[:-1],entity_id,storage_label,label_key(storage_label)))
                    values['storage_label'] = storage_label
                else:
                    values['storage_label'] = self._label(kind[:-1],entity_id,values['display_name'])
            columns = ['id','owner_id',*values]
            try:
                self.db.execute(f'INSERT INTO {kind}({",".join(columns)}) VALUES({",".join("?" for _ in columns)})',(entity_id,self.owner,*values.values()))
            except sqlite3.IntegrityError:
                raise ManagementError(409,'identity_conflict','A record already has this identity or stable label.') from None
            self._apply_links(kind,entity_id,groups,creators)
            self._audit(kind,entity_id,1,'create',clean.keys())
        return self.get(kind,entity_id)

    def create_platform(self, data):
        return self.create('platforms',data)

    def create_creator(self, data):
        return self.create('creators',data)

    def create_group(self, data):
        return self.create('groups',data)

    def upsert_source(self, data, expected_revision=None):
        clean = validate('sources',data)
        with self.store.transaction():
            matches = self.db.execute('SELECT * FROM sources WHERE owner_id=? AND platform_id=? AND (url=? OR (canonical_id IS NOT NULL AND canonical_id=?))',
                                      (self.owner,clean['platform_id'],clean['url'],clean['canonical_id'])).fetchall()
            if not matches:
                return self.create('sources',clean)
            if len(matches)>1:
                raise ManagementError(409,'identity_conflict','URL and canonical ID identify different sources. Review them before merging.')
            row = dict(matches[0])
            self._expect(row,expected_revision)
            self._reference('sources',row['id'])
            current = self.get('sources',row['id'])
            clean['creator_ids'] = sorted(set(current['creator_ids'] + clean['creator_ids']))
            clean['group_ids'] = sorted(set(current['group_ids'] + clean['group_ids']))
            _,groups,creators = self._relations('sources',clean,current)
            self._apply_links('sources',row['id'],groups,creators)
            self._touch('sources',row,'link',['creator_ids','group_ids'])
            return self.get('sources',row['id'])

    def get(self, kind, entity_id):
        row = self._row(kind,entity_id)
        row['active'] = bool(row['active'])
        if kind == 'creators':
            row['aliases'] = json.loads(row['aliases'])
            row['memberships'] = [dict(r) for r in self.db.execute('SELECT * FROM group_memberships WHERE owner_id=? AND creator_id=? AND valid_to IS NULL ORDER BY group_id',(self.owner,entity_id))]
            row['group_ids'] = [r['group_id'] for r in row['memberships']]
        if kind == 'sources':
            row['associations'] = []
            enabled = False
            for target,table in (('creator','source_creators'),('group','source_groups')):
                field = target+'_id'
                links = [dict(r) for r in self.db.execute(f'SELECT * FROM {table} WHERE owner_id=? AND source_id=? AND valid_to IS NULL ORDER BY {field}',(self.owner,entity_id))]
                row[target+'_ids'] = [r[field] for r in links]
                for link in links:
                    related = self._row(target+'s',link[field])
                    link['kind'], link['target_id'] = target, link[field]
                    row['associations'].append(link)
                    owner_enabled = bool(related['active'] and not related['deactivated_at'])
                    if target=='creator':
                        memberships = self.db.execute('SELECT m.active,g.active AS group_active,g.deactivated_at FROM group_memberships m JOIN groups g ON g.id=m.group_id AND g.owner_id=m.owner_id WHERE m.owner_id=? AND m.creator_id=? AND m.valid_to IS NULL',(self.owner,related['id'])).fetchall()
                        if memberships:
                            owner_enabled = owner_enabled and any(m['active'] and m['group_active'] and not m['deactivated_at'] for m in memberships)
                    enabled = enabled or bool(link['active'] and owner_enabled)
            platform = self._row('platforms',row['platform_id'])
            row['effective_enabled'] = bool(enabled and row['active'] and not row['deactivated_at'] and platform['active'] and not platform['deactivated_at'])
            row['permission_evidence'] = [dict(r) for r in self.db.execute('SELECT * FROM permission_evidence WHERE owner_id=? AND source_id=? ORDER BY rowid',(self.owner,entity_id))]
            row['permissions'] = {'acquisition':'UNKNOWN','usage':'UNKNOWN'}
            current_time = datetime.now(timezone.utc)
            # Historical evidence must not overrule a later checked decision.
            for evidence in sorted(row['permission_evidence'],key=lambda e:(datetime.fromisoformat(e['checked_at']),e['revision'],e['id'])):
                expired = evidence['expires_at'] and datetime.fromisoformat(evidence['expires_at']) <= current_time
                row['permissions'][evidence['kind']] = 'DENIED' if evidence['revoked_at'] else 'UNKNOWN' if expired else evidence['status']
        return row

    def list_entities(self, kind, limit=100, offset=0, query='', creator_id=None, group_id=None):
        kind = self._kind(kind)
        if type(limit) is not int or not 1<=limit<=200 or type(offset) is not int or offset<0 or len(query)>120:
            raise ManagementError(422,'pagination','Use a page size from 1 to 200 and a nonnegative offset.')
        field = 'label' if kind=='sources' else 'display_name'
        # LIKE wildcards are escaped; all values remain bound parameters.
        needle = '%'+query.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        where = f"owner_id=? AND {field} LIKE ? ESCAPE '\\'"
        params = [self.owner,needle]
        for target,entity_id in (('creator',creator_id),('group',group_id)):
            if entity_id:
                if kind!='sources':
                    raise ManagementError(422,'filter','Association filters apply to sources only.')
                self._row(target+'s',entity_id)
                where += f' AND id IN (SELECT source_id FROM source_{target}s WHERE owner_id=? AND {target}_id=? AND valid_to IS NULL)'
                params.extend([self.owner,entity_id])
        total = self.db.execute(f'SELECT count(*) FROM {kind} WHERE {where}',params).fetchone()[0]
        rows = self.db.execute(f'SELECT id FROM {kind} WHERE {where} ORDER BY created_at,id LIMIT ? OFFSET ?',(*params,limit,offset)).fetchall()
        return {'items':[self.get(kind,r['id']) for r in rows], 'total':total, 'limit':limit, 'offset':offset}

    def update_entity(self, kind, entity_id, patch, expected_revision, *, _restoring=False):
        self._kind(kind)
        if not patch or set(patch)-MODELS[kind].model_fields.keys():
            raise ManagementError(422,'validation','Only editable configuration fields can be changed.')
        with self.store.transaction():
            current = self.get(kind,entity_id)
            self._expect(current,expected_revision)
            merged = {key:current[key] for key in MODELS[kind].model_fields}
            merged.update(patch)
            values,groups,creators = self._relations(kind,validate(kind,merged),current,restoring=_restoring)
            try:
                self.db.execute(f'UPDATE {kind} SET '+','.join(f'{key}=?' for key in values)+' WHERE owner_id=? AND id=?',(*values.values(),self.owner,entity_id))
            except sqlite3.IntegrityError:
                raise ManagementError(409,'identity_conflict','URL or canonical identity already belongs to another source.') from None
            self._apply_links(kind,entity_id,groups,creators)
            self._touch(kind,current,'update',patch.keys())
            return self.get(kind,entity_id)

    def set_active(self, kind, entity_id, active, expected_revision, *, deactivate=False):
        if type(active) is not bool:
            raise ManagementError(422,'validation','Active state must be true or false.')
        with self.store.transaction():
            row = self._row(kind,entity_id)
            self._expect(row,expected_revision)
            self.db.execute(f'UPDATE {kind} SET active=?,deactivated_at=? WHERE owner_id=? AND id=?',(active,now() if deactivate else None,self.owner,entity_id))
            self._touch(kind,row,'deactivate' if deactivate else 'resume' if active else 'pause',['active','deactivated_at'])
            return self.get(kind,entity_id)

    def deactivate(self, kind, entity_id, expected_revision):
        return self.set_active(kind,entity_id,False,expected_revision,deactivate=True)

    def set_association(self, source_id, target_kind, target_id, active, expected_revision, *, detach=False):
        if target_kind not in ('creator','group') or type(active) is not bool:
            raise ManagementError(422,'validation','Choose a creator or group association and an active state.')
        table,field = 'source_'+target_kind+'s',target_kind+'_id'
        with self.store.transaction():
            row = self._row('sources',source_id)
            self._expect(row,expected_revision)
            self._row(target_kind+'s',target_id)
            existing = self.db.execute(f'SELECT * FROM {table} WHERE owner_id=? AND source_id=? AND {field}=? AND valid_to IS NULL',(self.owner,source_id,target_id)).fetchone()
            if existing:
                self.db.execute(f'UPDATE {table} SET active=?,valid_to=?,revision=revision+1 WHERE id=?',(active,now() if detach else None,existing['id']))
            elif not detach:
                self._reference(target_kind+'s',target_id)
                self.db.execute(f'INSERT INTO {table}(id,owner_id,source_id,{field},active) VALUES(?,?,?,?,?)',(str(uuid4()),self.owner,source_id,target_id,active))
            else:
                raise ManagementError(404,'not_found','Association not found.')
            self._touch('sources',row,'detach' if detach else 'association',['associations'])
            return self.get('sources',source_id)

    def detach_source(self, source_id, target_kind, target_id, expected_revision):
        return self.set_association(source_id,target_kind,target_id,False,expected_revision,detach=True)

    def add_permission(self, source_id, data, expected_revision):
        values = validate('permission',data)
        with self.store.transaction():
            row = self._row('sources',source_id)
            self._expect(row,expected_revision)
            values['revision'] = row['revision']+1
            columns = ['id','owner_id','source_id',*values]
            self.db.execute(f'INSERT INTO permission_evidence({",".join(columns)}) VALUES({",".join("?" for _ in columns)})',(str(uuid4()),self.owner,source_id,*values.values()))
            self._touch('sources',row,'permission',['permission_evidence'])
            return self.get('sources',source_id)

    def set_membership(self, creator_id, group_id, active, expected_revision):
        if type(active) is not bool:
            raise ManagementError(422,'validation','Active state must be true or false.')
        with self.store.transaction():
            row = self._row('creators',creator_id)
            self._expect(row,expected_revision)
            self._row('groups',group_id)
            current = self.db.execute('SELECT id FROM group_memberships WHERE owner_id=? AND creator_id=? AND group_id=? AND valid_to IS NULL',(self.owner,creator_id,group_id)).fetchone()
            if not current:
                raise ManagementError(404,'not_found','Current membership not found.')
            self.db.execute('UPDATE group_memberships SET active=?,revision=revision+1 WHERE id=?',(active,current['id']))
            self._touch('creators',row,'membership',['memberships'])
            return self.get('creators',creator_id)

    def history(self, kind, entity_id):
        self._row(kind,entity_id)
        return [dict(r) for r in self.db.execute('SELECT * FROM audit_logs WHERE owner_id=? AND entity_kind=? AND entity_id=? ORDER BY rowid',(self.owner,kind,entity_id))]

    def storage_destination(self, creator_id, discovered_at, status):
        if status not in ('Approved','Verify'):
            raise ManagementError(422,'status','Choose Approved or Verify.')
        row = self.get('creators',creator_id)
        label = self._row('groups',row['primary_storage_group_id'])['storage_label'] if row['primary_storage_group_id'] else row['storage_label']
        return f'{label}/{date_folder(discovered_at)}/{status}'
