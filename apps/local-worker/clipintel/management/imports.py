"""Bounded preview on an in-memory clone, then digest/revision-guarded atomic apply."""
import csv
from datetime import datetime
import hashlib
import io
import json
from pathlib import Path
import secrets
import sqlite3
import time
from uuid import UUID, uuid4
from .errors import ManagementError
from .models import MODELS
from .service import ManagementService, validate
from .store import open_store

COLLECTIONS = ('platforms','groups','creators','sources')
RELATIONS = ('memberships','associations','permission_evidence')
META = {'id','revision','created_at','updated_at','active','deactivated_at','storage_label'}
LISTS = {'aliases','creator_ids','group_ids'}
NUMBERS = {'revision','monitoring_interval'}
NULLABLE = {'adapter_key','canonical_id','monitoring_interval','primary_storage_group_id','deactivated_at','expires_at','revoked_at','valid_to'}
CSV_FIELDS = ['schema_version','record_type',*sorted(META | set().union(*(m.model_fields for m in MODELS.values())) | {'source_id','creator_id','group_id','kind','target_id','valid_from','valid_to','status','mechanism','scope','evidence_reference','checked_at','expires_at','revoked_at'})]


def neutralize(value):
    return "'"+value if value.startswith("'") or value.lstrip().startswith(('=','+','-','@')) else value


def unneutralize(value):
    return value[1:] if value.startswith("'") and (value[1:].startswith("'") or value[1:].lstrip().startswith(('=','+','-','@'))) else value


def join_cell(values):
    return ';'.join(v.replace('\\','\\\\').replace(';','\\;') for v in values)


def split_cell(text):
    parts,part,escaped = [],'',False
    for char in text:
        if escaped:
            part += char
            escaped = False
        elif char=='\\':
            escaped = True
        elif char==';':
            parts.append(part)
            part = ''
        else:
            part += char
    if escaped:
        part += '\\'
    return parts+[part] if text else []


def metadata(row):
    for key in ('id','source_id','creator_id','group_id','target_id'):
        if key in row:
            if not isinstance(row[key],str):
                raise ValueError()
            UUID(row[key])
    if 'revision' in row and (type(row['revision']) is not int or row['revision']<1):
        raise ValueError()
    if 'active' in row and type(row['active']) is not bool:
        raise ValueError()
    for key in ('created_at','updated_at','deactivated_at','valid_from','valid_to'):
        if row.get(key) is not None:
            if not isinstance(row[key],str) or datetime.fromisoformat(row[key]).utcoffset() is None:
                raise ValueError()


class ConfigurationIO:
    def __init__(self, service, previews=None):
        self.service = service
        self.previews = previews if previews is not None else {}

    def export_configuration(self):
        s = self.service
        result = {'schema_version':1}
        for kind in COLLECTIONS:
            result[kind] = []
            for row in s.db.execute(f'SELECT id FROM {kind} WHERE owner_id=? ORDER BY created_at,id',(s.owner,)):
                entity = s.get(kind,row['id'])
                result[kind].append({k:entity[k] for k in sorted(set(MODELS[kind].model_fields)|META) if k in entity})
        for key,table in (('memberships','group_memberships'),('permission_evidence','permission_evidence')):
            order = 'valid_from,id' if key=='memberships' else 'checked_at,revision,id'
            result[key] = [{k:(bool(r[k]) if k=='active' else r[k]) for k in r.keys() if k!='owner_id'} for r in s.db.execute(f'SELECT * FROM {table} WHERE owner_id=? ORDER BY {order}',(s.owner,))]
        result['associations'] = []
        for kind in ('creator','group'):
            for row in s.db.execute(f'SELECT * FROM source_{kind}s WHERE owner_id=? ORDER BY valid_from,id',(s.owner,)):
                result['associations'].append({**{k:(bool(row[k]) if k=='active' else row[k]) for k in row.keys() if k not in ('owner_id',kind+'_id')},'kind':kind,'target_id':row[kind+'_id']})
        return result

    def export_csv(self):
        text = io.StringIO(newline='')
        writer = csv.DictWriter(text,fieldnames=CSV_FIELDS)
        writer.writeheader()
        for kind,rows in self.export_configuration().items():
            if kind=='schema_version':
                continue
            for row in rows:
                cells = {'schema_version':'1','record_type':kind}
                for key,value in row.items():
                    string = join_cell(value) if isinstance(value,list) else json.dumps(value) if isinstance(value,bool) else '' if value is None else str(value)
                    cells[key] = neutralize(string)
                writer.writerow(cells)
        return text.getvalue()

    def _parse(self, raw, format):
        if len(raw)>5_000_000:
            raise ManagementError(413,'import_limit','Import limit is 5 MB.')
        try:
            if format=='json':
                data = json.loads(raw.decode('utf-8-sig'))
            elif format=='csv':
                reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig'),newline=''))
                if not reader.fieldnames or len(set(reader.fieldnames))!=len(reader.fieldnames) or set(reader.fieldnames)-set(CSV_FIELDS) or not {'schema_version','record_type'}<=set(reader.fieldnames):
                    raise ValueError()
                data = {'schema_version':1,**{k:[] for k in (*COLLECTIONS,*RELATIONS)}}
                for index,line in enumerate(reader):
                    if index>=10000:
                        raise ManagementError(413,'row_limit','Import limit is 10,000 rows.')
                    if None in line or None in line.values() or line['schema_version']!='1' or line['record_type'] not in (*COLLECTIONS,*RELATIONS):
                        raise ValueError()
                    row = {}
                    for key,value in line.items():
                        if key in ('schema_version','record_type') or value=='':
                            continue
                        value = unneutralize(value)
                        row[key] = split_cell(value) if key in LISTS else int(value) if key in NUMBERS else json.loads(value) if key=='active' else value
                    data[line['record_type']].append(row)
            else:
                raise ValueError()
            if not isinstance(data,dict) or data.get('schema_version')!=1 or set(data)-{'schema_version',*COLLECTIONS,*RELATIONS}:
                raise ValueError()
            for key in (*COLLECTIONS,*RELATIONS):
                if not isinstance(data.get(key,[]),list):
                    raise ValueError()
                data.setdefault(key,[])
            if sum(len(data[k]) for k in (*COLLECTIONS,*RELATIONS))>10000:
                raise ManagementError(413,'row_limit','Import limit is 10,000 rows.')
            return data
        except (ValueError,TypeError,UnicodeError,csv.Error,RecursionError):
            raise ManagementError(422,'import_format','Use valid UTF-8 JSON schema_version 1 or the documented CSV headers.') from None

    def _fingerprint(self):
        return hashlib.sha256(json.dumps(self.export_configuration(),sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    def _apply(self, data, service):
        errors,duplicates,remap,new_ids,lifecycle = [],[],{},set(),[]
        applied = 0
        for kind in COLLECTIONS:
            for index,row in enumerate(data[kind],1):
                service.db.execute('SAVEPOINT import_row')
                try:
                    if not isinstance(row,dict) or set(row)-set(MODELS[kind].model_fields)-META:
                        raise ValueError()
                    metadata(row)
                    payload = {k:row[k] for k in MODELS[kind].model_fields if k in row}
                    for field in ('group_ids','creator_ids'):
                        if field in payload:
                            payload[field] = [remap.get(i,i) for i in payload[field]]
                    for field in ('primary_storage_group_id','platform_id'):
                        if field in payload:
                            payload[field] = remap.get(payload[field],payload[field])
                    payload = validate(kind,payload)
                    entity_id = row.get('id',str(uuid4()))
                    existing = service.db.execute(f'SELECT id FROM {kind} WHERE owner_id=? AND id=?',(service.owner,entity_id)).fetchone()
                    if kind=='sources' and not existing:
                        matches = service.db.execute('SELECT id FROM sources WHERE owner_id=? AND platform_id=? AND (url=? OR canonical_id=?)',(service.owner,payload['platform_id'],payload['url'],payload['canonical_id'])).fetchall()
                        if len(matches)>1:
                            raise ManagementError(409,'identity_conflict','Conflicting URL and canonical identities.')
                        existing = matches[0] if matches else None
                    if existing:
                        duplicates.append({'collection':kind,'row':index,'existing_id':existing['id'],'action':'merge'})
                        remap[entity_id] = existing['id']
                        entity_id = existing['id']
                        current = service.get(kind,entity_id)
                        if row.get('storage_label',current.get('storage_label')) != current.get('storage_label'):
                            raise ManagementError(409,'storage_label','Import cannot rename a reserved storage label.')
                        if kind=='sources':
                            # Merging a shared source adds associations without detaching existing owners.
                            for field in ('creator_ids','group_ids'):
                                payload[field] = sorted(set(payload[field]+current[field]))
                        service.update_entity(kind,entity_id,payload,current['revision'],_restoring=True)
                    else:
                        if kind=='sources' and not payload['creator_ids'] and not payload['group_ids']:
                            historical = any(isinstance(link,dict) and link.get('source_id')==entity_id and link.get('valid_to') for link in data['associations'])
                            if not historical:
                                raise ManagementError(422,'association_required','Unlinked imports require retained association history.')
                        service.create(kind,payload,entity_id=entity_id,storage_label=row.get('storage_label'),_restoring=True)
                        new_ids.add(entity_id)
                    lifecycle.append((kind,entity_id,row))
                    applied += 1
                except (ManagementError,ValueError,TypeError,KeyError,sqlite3.IntegrityError) as err:
                    service.db.execute('ROLLBACK TO import_row')
                    detail = err.detail() if isinstance(err,ManagementError) else {'code':'invalid_row','message':'Invalid fields, IDs, timestamps or conflicting relationships.','fields':[]}
                    errors.append({'collection':kind,'row':index,**detail})
                finally:
                    service.db.execute('RELEASE import_row')
        for kind in RELATIONS:
            for index,row in enumerate(data[kind],1):
                service.db.execute('SAVEPOINT import_relation')
                try:
                    parent_kind,parent_id,changed = self._relation(kind,row,service,remap,new_ids)
                    if changed and parent_id not in new_ids:
                        duplicates.append({'collection':kind,'row':index,'existing_id':parent_id,'action':'merge evidence or relationship'})
                        current = service._row(parent_kind,parent_id)
                        service._touch(parent_kind,current,'import_'+kind,[kind])
                    applied += 1
                except (ManagementError,ValueError,TypeError,KeyError,sqlite3.IntegrityError) as err:
                    service.db.execute('ROLLBACK TO import_relation')
                    detail = err.detail() if isinstance(err,ManagementError) else {'code':'invalid_relation','message':'Invalid relationship or evidence fields.','fields':[]}
                    errors.append({'collection':kind,'row':index,**detail})
                finally:
                    service.db.execute('RELEASE import_relation')
        # Restore state only after the full graph exists; historical parents need not be reactivated.
        for kind,entity_id,row in lifecycle:
            if 'active' in row or row.get('deactivated_at'):
                current = service._row(kind,entity_id)
                service.set_active(kind,entity_id,row.get('active',True),current['revision'],deactivate=bool(row.get('deactivated_at')))
            if entity_id in new_ids:
                fields = {k:row[k] for k in ('revision','created_at','updated_at','deactivated_at') if k in row}
                if fields:
                    service.db.execute(f'UPDATE {kind} SET '+','.join(f'{key}=?' for key in fields)+' WHERE owner_id=? AND id=?',(*fields.values(),service.owner,entity_id))
        return applied,errors,duplicates

    def _relation(self, kind, row, service, remap, new_ids):
        if not isinstance(row,dict):
            raise ValueError()
        row = dict(row)
        metadata(row)
        for field in ('source_id','creator_id','group_id','target_id'):
            if field in row:
                row[field] = remap.get(row[field],row[field])
        if kind=='permission_evidence':
            allowed = {'id','revision','source_id','kind','status','mechanism','scope','evidence_reference','checked_at','expires_at','revoked_at'}
            if set(row)-allowed:
                raise ValueError()
            values = validate('permission',{k:v for k,v in row.items() if k not in ('id','revision','source_id')})
            service._row('sources',row['source_id'])
            values = {**values,'id':row.get('id',str(uuid4())),'revision':row.get('revision',1),'source_id':row['source_id'],'owner_id':service.owner}
            old = service.db.execute('SELECT * FROM permission_evidence WHERE id=?',(values['id'],)).fetchone()
            if old:
                if dict(old)!=values:
                    raise ValueError()
                return 'sources',row['source_id'],False
            service.db.execute(f'INSERT INTO permission_evidence({",".join(values)}) VALUES({",".join("?" for _ in values)})',tuple(values.values()))
            return 'sources',row['source_id'],True
        row = {'valid_to':None,'active':True,'revision':1,**row}
        allowed = {'id','revision','active','valid_from','valid_to','creator_id','group_id'} if kind=='memberships' else {'id','revision','active','valid_from','valid_to','source_id','kind','target_id'}
        if set(row)-allowed or not row.get('id') or not row.get('valid_from'):
            raise ValueError()
        if kind=='memberships':
            table,parent,target = 'group_memberships','creator_id','group_id'
        else:
            target_kind = row.pop('kind')
            if target_kind not in ('creator','group'):
                raise ValueError()
            target = target_kind+'_id'
            row[target] = row.pop('target_id')
            table,parent = 'source_'+target_kind+'s','source_id'
        for field in (parent,target):
            service._row(field.removesuffix('_id')+'s',row[field])
        row.update(owner_id=service.owner)
        current = service.db.execute(f'SELECT * FROM {table} WHERE owner_id=? AND id=?',(service.owner,row['id'])).fetchone()
        if current:
            if dict(current) != row:
                raise ValueError()
            return parent.removesuffix('_id')+'s',row[parent],False
        pair = service.db.execute(f'SELECT * FROM {table} WHERE owner_id=? AND {parent}=? AND {target}=? AND valid_to IS NULL',(service.owner,row[parent],row[target])).fetchone()
        if row.get('valid_to') is None:
            if not pair:
                raise ValueError()  # A current association must agree with its entity's explicit ID lists.
            if row[parent] in new_ids:
                service.db.execute(f'UPDATE {table} SET '+','.join(f'{k}=?' for k in row)+' WHERE id=?',(*row.values(),pair['id']))
            # Existing source merges retain its independent live association state.
        else:
            service.db.execute(f'INSERT INTO {table}({",".join(row)}) VALUES({",".join("?" for _ in row)})',tuple(row.values()))
        return parent.removesuffix('_id')+'s',row[parent],bool(row.get('valid_to'))

    def preview_import(self, raw, format, duplicate_policy='reject'):
        if duplicate_policy not in ('reject','merge'):
            raise ManagementError(422,'duplicate_policy','Choose reject or explicitly allow merge.')
        self.previews.update({})
        expired = [key for key,value in self.previews.items() if value['expires']<time.monotonic()]
        for key in expired:
            self.previews.pop(key)
        if len(self.previews)>=4:
            raise ManagementError(409,'preview_limit','At most four previews may be pending. Confirm one or wait for expiry.')
        try:
            data = self._parse(raw,format)
        except ManagementError as err:
            if err.status==413:
                raise
            return {'id':str(uuid4()),'digest':'','can_apply':False,'errors':[{'collection':'file','row':0,**err.detail()}],'duplicates':[],'count':0}
        clone = open_store(Path(':memory:'),self.service.owner)
        try:
            self.service.db.backup(clone.conn)
            count,errors,duplicates = self._apply(data,ManagementService(clone))
        finally:
            clone.close()
        can_apply = not errors and (not duplicates or duplicate_policy=='merge')
        preview_id = str(uuid4())
        digest = hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        # Invalid input (possibly credential-bearing) is never retained.
        if can_apply:
            self.previews[preview_id] = {'data':data,'digest':digest,'fingerprint':self._fingerprint(),'expires':time.monotonic()+900,'owner':self.service.owner}
        return {'id':preview_id,'digest':digest,'can_apply':can_apply,'errors':errors,'duplicates':duplicates,'count':count,'expires_in_seconds':900}

    def apply_import(self, preview_id, digest):
        preview = self.previews.get(preview_id)
        if not preview or preview['owner']!=self.service.owner or preview['expires']<time.monotonic() or not isinstance(digest,str) or not secrets.compare_digest(preview['digest'],digest):
            raise ManagementError(409,'preview_invalid','Preview is invalid, expired, consumed or has a mismatched digest. Preview again.')
        with self.service.store.transaction():
            if preview['fingerprint']!=self._fingerprint():
                raise ManagementError(409,'preview_stale','Configuration changed after preview. Preview again before confirming.')
            from clipintel.synchronization.capture import suppress_capture,mark_configuration_changed
            with suppress_capture(self.service.store):
                applied,errors,_ = self._apply(preview['data'],self.service)
            if errors:
                raise ManagementError(409,'import_conflict','Import no longer validates; no changes were applied.')
            mark_configuration_changed(self.service.store,'import',self.service.owner)
        self.previews.pop(preview_id)
        return {'applied':applied}
