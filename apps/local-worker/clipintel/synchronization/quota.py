"""Project-wide coordination; remote outages never grant a local allowance."""
from dataclasses import dataclass
from datetime import datetime,timezone
import hashlib
import json
from uuid import UUID,uuid4
from clipintel.integrations.youtube_quota import YouTubeQuota,QuotaReservation,ENDPOINTS,pacific_day
from clipintel.discovery.models import stamp,utc
from clipintel.management.errors import ManagementError
from .models import canonical


@dataclass(frozen=True)
class CentralReservation(QuotaReservation):
    generation: int


class QuotaCoordinator:
    def __init__(self,store,remote=None,*,clock=None,recovery=None,console_limit=10_000):
        self.store,self.remote,self.recovery=store,remote,recovery
        self.clock=clock or (lambda:datetime.now(timezone.utc));self.limit=min(console_limit,8000)

    def _binding(self,project):
        return self.store.db.execute('SELECT * FROM sync_quota_bindings WHERE owner_id=? AND project_reference=?',(self.store.owner,project)).fetchone()

    def transfer(self,project_reference,mode,expected_generation,operation_id,now=None):
        UUID(operation_id);now=utc(now or self.clock())
        local=YouTubeQuota(self.store,project_reference,clock=self.clock,console_limit=self.limit)
        current=self._binding(project_reference)
        if mode not in ('local','cloud') or not self.recovery or not self.remote:raise ValueError('Coordinated transfer unavailable')
        previous=self.store.db.execute('SELECT * FROM sync_operations WHERE owner_id=? AND id=?',(self.store.owner,operation_id)).fetchone()
        if previous:
            request=json.loads(previous['result'])['request']
            if (request['project_reference'],request['mode'],request['expected_generation'])!=(project_reference,mode,expected_generation):raise ValueError('Quota operation conflict')
            if previous['state']=='complete':return json.loads(previous['result'])['ack']
        else:
            if (current['generation'] if current else 0)!=expected_generation:raise ValueError('Quota generation conflict')
            status=local.status(now);spent=status['reserved_units']+status['attempted_units']
            if current and current['quota_day']==pacific_day(now):spent=max(spent,current['spent_watermark'])
            request={'project_reference':project_reference,'mode':mode,'expected_generation':expected_generation,'operation_id':operation_id,
                'quota_day':pacific_day(now),'spent_watermark':spent,'limit_units':self.limit}
            self.recovery.prepare_quota(request)
            with self.store.store.transaction():
                self.store.capacity(reservation=16384)
                current=self._binding(project_reference)
                if (current['generation'] if current else 0)!=expected_generation or current and current['mode']=='quiescing':raise ValueError('Quota changed during transfer')
                status=local.status(now)
                spent=max(spent,status['reserved_units']+status['attempted_units'])
                request={**request,'spent_watermark':spent}
                self.store.db.execute("INSERT INTO sync_quota_bindings(owner_id,project_reference,mode,generation,quota_day,spent_watermark,operation_id) VALUES(?,?,'quiescing',?,?,?,?) "
                    "ON CONFLICT(owner_id,project_reference) DO UPDATE SET mode='quiescing',operation_id=excluded.operation_id",
                    (self.store.owner,project_reference,expected_generation,request['quota_day'],spent,operation_id))
                self.store.db.execute('INSERT INTO sync_operations(owner_id,id,kind,request_digest,retry_at,result) VALUES(?,?,?,?,?,?)',
                    (self.store.owner,operation_id,'quota-transfer',hashlib.sha256(canonical(request)).hexdigest(),stamp(now),canonical({'request':request}).decode()))
            # SQLite is now quiescing. Advance the journal to the final atomic
            # baseline before network I/O; a crash in between remains pending.
            self.recovery.prepare_quota(request)
        ack=self.remote.rpc('transfer_quota',request)
        if ack['owner_id']!=self.store.owner or ack['project_reference']!=project_reference or ack['generation']!=expected_generation+1 or ack['mode'] not in ('quiescing',mode) or ack['quota_day']!=pacific_day(now) or ack['spent_watermark']<request['spent_watermark'] or abs((utc(ack['server_time'])-utc(now)).total_seconds())>30:raise ValueError('Invalid shared quota acknowledgement')
        self.recovery.record_quota(ack,operation_id)
        with self.store.store.transaction():
            changed=self.store.db.execute('UPDATE sync_quota_bindings SET mode=?,generation=?,quota_day=?,spent_watermark=? WHERE owner_id=? AND project_reference=? AND operation_id=?',
                (ack['mode'],ack['generation'],ack['quota_day'],ack['spent_watermark'],self.store.owner,project_reference,operation_id))
            if changed.rowcount!=1:raise ValueError('Quota transfer superseded')
            self.store.db.execute('UPDATE sync_operations SET state=?,result=? WHERE owner_id=? AND id=?',
                ('complete' if ack['mode']!='quiescing' else 'pending',canonical({'request':request,'ack':ack}).decode(),self.store.owner,operation_id))
            if ack['mode']=='local':
                # Conservatively transfer the whole remote spend, not an empty local day.
                self.store.db.execute('INSERT INTO provider_quota_days(owner_id,provider,project_reference,quota_day,bucket,attempted_units) VALUES(?,?,?,?,?,?) '
                    'ON CONFLICT(owner_id,provider,project_reference,quota_day,bucket) DO UPDATE SET attempted_units=max(attempted_units,excluded.attempted_units)',
                    (self.store.owner,'youtube',project_reference,ack['quota_day'],'ordinary',ack['spent_watermark']))
        return ack

    def reserve(self,project_reference,endpoint,operation_id=None,now=None):
        local=YouTubeQuota(self.store,project_reference,clock=self.clock,console_limit=self.limit)
        if endpoint not in ENDPOINTS:raise ValueError('Unsupported quota endpoint')
        now=utc(now or self.clock());operation_id=operation_id or str(uuid4());UUID(operation_id)
        binding=self._binding(project_reference)
        if self.recovery:
            state,pending=self.recovery.quota_state(project_reference)
            if pending or state and (not binding or binding['generation']<state['generation']):
                raise ManagementError(409,'quota_recovery_required','Project quota must reconcile before polling.')
        if not binding or binding['mode']=='local':return local.reserve(endpoint,now)
        if binding['mode']!='cloud' or self.remote is None:raise ManagementError(409,'quota_coordinator_unavailable','Shared project coordinator unavailable.')
        response=self.remote.rpc('reserve_quota',{'project_reference':project_reference,'endpoint':endpoint,'operation_id':operation_id,'limit_units':self.limit})
        if response['project_reference']!=project_reference or response['endpoint']!=endpoint or response['quota_day']!=pacific_day(now) or response['units']!=1 or response['generation']!=binding['generation']:raise ValueError('Invalid quota reservation')
        return CentralReservation(response['reservation_id'],self.store.owner,'youtube',project_reference,response['quota_day'],'ordinary',endpoint,1,response['generation'])

    def record_attempt(self,reservation):
        if isinstance(reservation,CentralReservation):return self._remote_attempt(reservation,'attempted')
        return YouTubeQuota(self.store,reservation.project_reference,clock=self.clock,console_limit=self.limit).record_attempt(reservation)

    def finish(self,reservation,outcome):
        if isinstance(reservation,CentralReservation):return self._remote_attempt(reservation,outcome)
        return YouTubeQuota(self.store,reservation.project_reference,clock=self.clock,console_limit=self.limit).finish(reservation,outcome)

    def _remote_attempt(self,reservation,outcome):
        import re
        if reservation.owner_id!=self.store.owner or not re.fullmatch('[a-z_-]{1,60}',outcome):raise ValueError('Invalid quota attempt')
        if self.remote is None:raise ManagementError(409,'quota_coordinator_unavailable','Shared quota attempt remains conservatively charged.')
        return self.remote.rpc('record_attempt',{'reservation_id':reservation.id,'project_reference':reservation.project_reference,'operation_id':str(uuid4()),'outcome':outcome})
