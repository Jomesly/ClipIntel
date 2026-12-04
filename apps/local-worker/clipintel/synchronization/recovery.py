"""Protected nonsecret rollback fence, deliberately outside SQLite backups."""
from dataclasses import dataclass
from contextlib import contextmanager
from functools import wraps
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID, uuid4
from clipintel.security import protect_directory
from .models import canonical
from clipintel.discovery.models import utc


def serialized(method):
    @wraps(method)
    def invoke(self,*args,**kwargs):
        with self._lock():return method(self,*args,**kwargs)
    return invoke


@dataclass(frozen=True)
class RecoveryDecision:
    ready: bool
    reason: str


class RecoveryFence:
    def __init__(self, protected_app_data_path, owner_id, *, clock=None):
        self.directory = protect_directory(Path(protected_app_data_path))
        self.owner = str(UUID(owner_id))
        self.path = self.directory / 'sync-recovery.json'
        self.clock = clock or (lambda:datetime.now(timezone.utc))

    @contextmanager
    def _lock(self):
        path=self.directory/'sync-recovery.lock'
        if path.is_symlink() or path.is_junction():raise ValueError('Invalid recovery lock')
        with path.open('a+b') as handle:
            if os.name=='nt':
                import msvcrt
                if handle.seek(0,2)==0:handle.write(b'0');handle.flush()
                handle.seek(0);msvcrt.locking(handle.fileno(),msvcrt.LK_LOCK,1)
                try:yield
                finally:handle.seek(0);msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
            else:
                import fcntl
                os.chmod(path,0o600);fcntl.flock(handle,fcntl.LOCK_EX)
                try:yield
                finally:fcntl.flock(handle,fcntl.LOCK_UN)

    def _read(self):
        if self.path.is_symlink() or self.path.is_junction() or self.path.stat().st_size > 65536:
            raise ValueError('Invalid recovery journal')
        record = json.loads(self.path.read_text(encoding='utf-8'))
        digest = record.pop('digest')
        if digest != hashlib.sha256(canonical(record)).hexdigest():
            raise ValueError('Invalid recovery checksum')
        if set(record) != {'version','owner_id','installation_id','accounts','quotas','pending','quota_pending'} or record['version'] != 1 or record['owner_id'] != self.owner:
            raise ValueError('Invalid recovery identity')
        UUID(record['installation_id'])
        return record

    def _write(self, record):
        encoded = canonical({**record, 'digest': hashlib.sha256(canonical(record)).hexdigest()})
        if len(encoded) > 65536: raise ValueError('Recovery journal capacity reached')
        if self.path.is_symlink() or self.path.is_junction(): raise ValueError('Invalid recovery path')
        # An exclusive file in the owner-only directory cannot follow a planted link.
        temporary = self.directory / ('journal-' + uuid4().hex + '.tmp')
        with temporary.open('xb') as handle:
            if os.name != 'nt': os.chmod(temporary, 0o600)
            handle.write(encoded); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, self.path)

    @serialized
    def initialize_new(self, *, confirmed_new=False):
        if confirmed_new is not True or self.path.exists():
            raise ValueError('Explicit new-install confirmation required; existing history is never reset')
        self._write({'version':1,'owner_id':self.owner,'installation_id':str(uuid4()),'accounts':{},'quotas':{},'pending':{},'quota_pending':{}})

    @serialized
    def quota_state(self,project_reference):
        record=self._read()
        pending=any(op['project_reference']==project_reference for op in record['quota_pending'].values())
        return record['quotas'].get(project_reference),pending

    @serialized
    def prepare_quota(self,request):
        if set(request)!={'project_reference','mode','expected_generation','operation_id','quota_day','spent_watermark','limit_units'}:raise ValueError('Invalid quota recovery operation')
        import re
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}',request['project_reference']) or request['mode'] not in ('local','cloud') or any(type(request[k]) is not int or request[k]<0 for k in ('expected_generation','spent_watermark','limit_units')):raise ValueError('Invalid quota watermark')
        UUID(request['operation_id'])
        record=self._read();existing=record['quota_pending'].get(request['operation_id'])
        if existing and existing!=request:
            if {k:v for k,v in existing.items() if k!='spent_watermark'}!={k:v for k,v in request.items() if k!='spent_watermark'} or request['spent_watermark']<existing['spent_watermark']:raise ValueError('Quota operation conflict')
        record['quota_pending'][request['operation_id']]=request
        record['quotas'].setdefault(request['project_reference'],{'mode':'quiescing','generation':request['expected_generation'],'quota_day':request['quota_day'],'spent_watermark':request['spent_watermark'],'limit_units':request['limit_units']})
        self._write(record)

    @serialized
    def record_quota(self,ack,operation_id):
        fields={'project_reference','mode','generation','quota_day','spent_watermark','limit_units'}
        if not fields.issubset(ack) or set(ack)-fields-{'owner_id','server_time'}:raise ValueError('Invalid quota acknowledgement')
        if ack.get('owner_id',self.owner)!=self.owner or ack['mode'] not in ('local','quiescing','cloud') or any(type(ack[k]) is not int or ack[k]<0 for k in ('generation','spent_watermark','limit_units')):raise ValueError('Invalid quota acknowledgement')
        record=self._read();old=record['quotas'].get(ack['project_reference'],{})
        if ack['generation']<old.get('generation',0) or ack['quota_day']==old.get('quota_day') and ack['spent_watermark']<old.get('spent_watermark',0):raise ValueError('Quota watermark regressed')
        record['quotas'][ack['project_reference']]={k:ack[k] for k in fields if k!='project_reference'}
        if ack['mode']!='quiescing':record['quota_pending'].pop(operation_id,None)
        self._write(record)

    @serialized
    def prepare_enrollment(self, operation):
        allowed = {'operation_id','account_id','target','expected_generation'}
        if set(operation) != allowed or operation['target'] not in ('local','cloud') or type(operation['expected_generation']) is not int or operation['expected_generation'] < 0:
            raise ValueError('Invalid recovery operation')
        for key in ('operation_id','account_id'): UUID(operation[key])
        record = self._read(); previous = record['pending'].get(operation['operation_id'])
        if previous is not None and previous != operation: raise ValueError('Recovery operation conflict')
        record['pending'][operation['operation_id']] = operation
        record['accounts'].setdefault(operation['account_id'], {'generation':operation['expected_generation'],'authority':'quiescing'})
        self._write(record)

    @serialized
    def record_watermark(self, ack):
        if set(ack) != {'account_id','generation','authority','operation_id'} or ack['authority'] not in ('local','quiescing','cloud') or type(ack['generation']) is not int or ack['generation'] < 0:
            raise ValueError('Invalid recovery acknowledgement')
        UUID(ack['account_id']); UUID(ack['operation_id'])
        record = self._read(); old = record['accounts'].get(ack['account_id'], {})
        if ack['generation'] < old.get('generation',0): raise ValueError('Recovery generation regressed')
        record['accounts'][ack['account_id']] = {key:ack[key] for key in ('generation','authority')}
        if ack['authority'] != 'quiescing': record['pending'].pop(ack['operation_id'],None)
        self._write(record)

    @serialized
    def reconcile(self, store, remote):
        try:
            record = self._read()
            if store.owner_id != self.owner: raise ValueError('Owner mismatch')
            rows = store.conn.execute('SELECT * FROM sync_authorities WHERE owner_id=?',(self.owner,)).fetchall() if store.sync_schema else []
            for row in rows:
                if row['generation'] > record['accounts'].get(row['account_id'],{}).get('generation',-1):
                    return RecoveryDecision(False,'journal_older_than_database')
            if not record['accounts'] and not record['quotas'] and not record['pending'] and not record['quota_pending']:
                return RecoveryDecision(True,'new_unenrolled_installation')
            if remote is None or not store.sync_schema: return RecoveryDecision(False,'remote_reconciliation_required')
            health = remote.rpc('read_health',{})
            if health['owner_id'] != self.owner: raise ValueError('Foreign recovery authority')
            if abs((utc(health['server_time'])-utc(self.clock())).total_seconds())>30: raise ValueError('Recovery clock skew')
            states = {value['account_id']:value for value in health['authorities']}
            for account, watermark in record['accounts'].items():
                if not store.conn.execute('SELECT 1 FROM provider_accounts WHERE owner_id=? AND id=?',(self.owner,account)).fetchone():
                    return RecoveryDecision(False,'restored_configuration_missing')
                state = states.get(account)
                if not state or state['owner_id'] != self.owner or type(state['generation']) is not int or state['generation'] < watermark['generation'] or state['authority'] not in ('local','cloud') or utc(state['grant_until'])<=utc(self.clock()):
                    return RecoveryDecision(False,'remote_authority_pending')
            for operation in record['pending'].values():
                state=states.get(operation['account_id'])
                if not state or state['generation']<operation['expected_generation']+1 or state['authority']!=operation['target']:
                    return RecoveryDecision(False,'pending_enrollment_requires_resume')
            record['pending']={}
            from clipintel.integrations.youtube_quota import pacific_day
            quota_states={q['project_reference']:q for q in health['quotas']}
            for project,watermark in record['quotas'].items():
                state=quota_states.get(project)
                if not state or state['generation']<watermark['generation'] or state['mode'] not in ('local','cloud') or state['quota_day']!=pacific_day(health['server_time']) or state['quota_day']==watermark['quota_day'] and state['spent_watermark']<watermark['spent_watermark']:
                    return RecoveryDecision(False,'quota_reconciliation_required')
                record['quotas'][project]={k:state[k] for k in ('mode','generation','quota_day','spent_watermark','limit_units')}
            for operation in record['quota_pending'].values():
                state=quota_states.get(operation['project_reference'])
                if not state or state['generation']<operation['expected_generation']+1 or state['mode']!=operation['mode']:return RecoveryDecision(False,'quota_enrollment_pending')
            record['quota_pending']={}
            # Journal advances first: a crash before SQLite commit remains fail-closed.
            for account in record['accounts']:
                record['accounts'][account] = {key:states[account][key] for key in ('generation','authority')}
            self._write(record)
            with store.transaction():
                for account in record['accounts']:
                    state = states[account]
                    store.conn.execute('INSERT INTO sync_authorities(owner_id,account_id,authority,generation,grant_until) VALUES(?,?,?,?,?) '
                        'ON CONFLICT(owner_id,account_id) DO UPDATE SET authority=excluded.authority,generation=excluded.generation,grant_until=excluded.grant_until',
                        (self.owner,account,state['authority'],state['generation'],state['grant_until']))
                for project,state in record['quotas'].items():
                    store.conn.execute('INSERT INTO sync_quota_bindings(owner_id,project_reference,mode,generation,quota_day,spent_watermark) VALUES(?,?,?,?,?,?) '
                        'ON CONFLICT(owner_id,project_reference) DO UPDATE SET mode=excluded.mode,generation=excluded.generation,quota_day=excluded.quota_day,spent_watermark=excluded.spent_watermark',
                        (self.owner,project,state['mode'],state['generation'],state['quota_day'],state['spent_watermark']))
                    if state['mode']=='local':
                        store.conn.execute('INSERT INTO provider_quota_days(owner_id,provider,project_reference,quota_day,bucket,attempted_units) VALUES(?,?,?,?,?,?) '
                            'ON CONFLICT(owner_id,provider,project_reference,quota_day,bucket) DO UPDATE SET attempted_units=max(attempted_units,excluded.attempted_units)',
                            (self.owner,'youtube',project,state['quota_day'],'ordinary',state['spent_watermark']))
            return RecoveryDecision(True,'remote_reconciled')
        except (OSError,ValueError,KeyError,TypeError,ConnectionError):
            return RecoveryDecision(False,'recovery_required')
