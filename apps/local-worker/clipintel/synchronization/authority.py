"""Server-led authority transfer; no network inside SQLite transactions."""
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json
from uuid import UUID
from clipintel.discovery.models import stamp, utc
from .models import AuthorityGrant, canonical
from .store import SyncStore


@dataclass(frozen=True)
class HandoffState:
    authority: str
    generation: int


class AuthorityCoordinator:
    def __init__(self, store, remote, clock, *, recovery, fixture=False):
        self.store,self.remote,self.clock,self.recovery,self.fixture = store,remote,clock,recovery,fixture
        self.sync = SyncStore(store)

    def begin_handoff(self, account_id, target, expected_generation, operation_id):
        UUID(account_id); UUID(operation_id)
        if target not in ('local','cloud') or type(expected_generation) is not int or expected_generation < 0: raise ValueError('Invalid authority transfer')
        operation = {'account_id':account_id,'target':target,'expected_generation':expected_generation,'operation_id':operation_id}
        digest = hashlib.sha256(canonical(operation)).hexdigest()
        previous = self.store.conn.execute('SELECT * FROM sync_operations WHERE owner_id=? AND id=?',(self.store.owner_id,operation_id)).fetchone()
        if previous:
            if previous['request_digest'] != digest: raise ValueError('Authority operation conflict')
            if previous['state'] == 'complete':
                result = json.loads(previous['result'])['ack']; return HandoffState(result['authority'],result['generation'])
            return self.resume_handoff(operation_id)
        account = self.store.conn.execute('SELECT provenance FROM provider_accounts WHERE owner_id=? AND id=?',(self.store.owner_id,account_id)).fetchone()
        if not account or (account['provenance']=='fixture') != self.fixture: raise ValueError('Authority provenance mismatch')
        current = self.sync.authority(account_id)
        if current['generation'] != expected_generation or current['authority'] == 'quiescing' or current['authority'] == target:
            raise ValueError('Authority generation conflict')
        self.sync.capacity(16384)
        self.recovery.prepare_enrollment(operation)
        with self.store.transaction():
            current=self.sync.authority(account_id)
            if current['generation']!=expected_generation or current['authority'] not in ('local','cloud') or current['authority']==target:
                raise ValueError('Authority changed before handoff')
            self.store.conn.execute("INSERT INTO sync_authorities(owner_id,account_id,authority,generation,operation_id,target) VALUES(?,?,'quiescing',?,?,?) "
                "ON CONFLICT(owner_id,account_id) DO UPDATE SET authority='quiescing',operation_id=excluded.operation_id,target=excluded.target",
                (self.store.owner_id,account_id,expected_generation,operation_id,target))
            deadline = self.store.conn.execute("SELECT max(lease_until) FROM processing_jobs WHERE owner_id=? AND account_id=? AND state='running'",(self.store.owner_id,account_id)).fetchone()[0]
            self.store.conn.execute("UPDATE processing_jobs SET state='pending',fence=fence+1,lease_owner=NULL,lease_until=NULL WHERE owner_id=? AND account_id=? AND state='running'",(self.store.owner_id,account_id))
            self.store.conn.execute("UPDATE monitoring_runs SET outcome='cancelled',ended_at=?,error_code='authority_transfer',coverage='partial' WHERE owner_id=? AND account_id=? AND outcome='running'",(stamp(self.clock()),self.store.owner_id,account_id))
            request = {**operation,'drain_until':stamp(utc(deadline or self.clock())+timedelta(seconds=30))}
            self.store.conn.execute('INSERT INTO sync_operations(owner_id,id,kind,request_digest,retry_at,result) VALUES(?,?,?,?,?,?)',
                (self.store.owner_id,operation_id,'authority',digest,stamp(self.clock()),canonical({'request':request}).decode()))
        return self.resume_handoff(operation_id)

    def resume_handoff(self, operation_id):
        row = self.store.conn.execute("SELECT * FROM sync_operations WHERE owner_id=? AND id=? AND kind='authority'",(self.store.owner_id,operation_id)).fetchone()
        if not row: raise ValueError('Unknown authority operation')
        saved = json.loads(row['result'])
        if row['state'] == 'complete': return HandoffState(saved['ack']['authority'],saved['ack']['generation'])
        request = saved['request']
        ack = self.remote.rpc('transfer_authority',request)
        if ack['owner_id'] != self.store.owner_id or ack['account_id'] != request['account_id'] or ack['generation'] != request['expected_generation']+1 or ack['authority'] not in ('quiescing',request['target']):
            raise ValueError('Invalid authority acknowledgement')
        if abs((utc(ack['server_time'])-utc(self.clock())).total_seconds())>30 or utc(ack['grant_until'])<=utc(self.clock()):
            raise ValueError('Authority clock or grant invalid')
        if ack['authority']!='quiescing' and utc(ack['server_time'])<utc(request['drain_until']):
            raise ValueError('Outstanding request drain is not complete')
        self.recovery.record_watermark({key:ack[key] for key in ('account_id','generation','authority')} | {'operation_id':operation_id})
        with self.store.transaction():
            changed=self.store.conn.execute("UPDATE sync_authorities SET authority=?,generation=?,grant_until=? WHERE owner_id=? AND account_id=? AND operation_id=? AND authority='quiescing' AND generation<=? AND target=?",
                (ack['authority'],ack['generation'],stamp(ack['grant_until']),self.store.owner_id,request['account_id'],operation_id,ack['generation'],request['target']))
            if changed.rowcount!=1:raise ValueError('Authority operation superseded')
            self.store.conn.execute('UPDATE sync_operations SET state=?,result=? WHERE owner_id=? AND id=?',
                ('complete' if ack['authority'] != 'quiescing' else 'pending',canonical({'request':request,'ack':ack}).decode(),self.store.owner_id,operation_id))
        return HandoffState(ack['authority'],ack['generation'])

    def authorize_claim(self, account_id, request_deadline):
        if not self.recovery.reconcile(self.store,self.remote).ready: raise ValueError('Recovery required')
        state = self.sync.authority(account_id)
        if state['authority'] != 'local': raise ValueError('Local authority unavailable')
        expiry = utc(state['grant_until']) if state.get('grant_until') else utc(self.clock())+timedelta(seconds=120)
        if utc(request_deadline)+timedelta(seconds=30) >= expiry: raise ValueError('Authority grant too short')
        return AuthorityGrant(account_id=account_id,generation=state['generation'],authority='local',expires_at=expiry)

    def validate_commit(self, grant, now):
        state = self.sync.authority(grant.account_id)
        if state['authority'] != grant.authority or state['generation'] != grant.generation or utc(now)>=grant.expires_at:
            raise ValueError('Stale authority grant')
