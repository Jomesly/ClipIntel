"""Minimal configuration mirror captured only after committed mutation state."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime,timedelta,timezone
import hashlib
import json
from uuid import UUID,uuid5
from .models import ConfigChunk,canonical,CONFIG_FIELDS,ConfigRecord
from pydantic import TypeAdapter


@contextmanager
def suppress_capture(store):
    previous=getattr(store,'sync_capture_suppressed',False)
    store.sync_capture_suppressed=True
    try:yield
    finally:store.sync_capture_suppressed=previous


def mark_configuration_changed(store,scope,entity_id):
    if not getattr(store,'sync_schema',False) or getattr(store,'sync_capture_suppressed',False):return 0
    from .store import SyncStore
    with store.transaction():
        SyncStore(store).capacity(8192)
        store.conn.execute('INSERT INTO sync_config_state(owner_id,epoch) VALUES(?,1) '
            'ON CONFLICT(owner_id) DO UPDATE SET epoch=epoch+1',(store.owner_id,))
        epoch=store.conn.execute('SELECT epoch FROM sync_config_state WHERE owner_id=?',(store.owner_id,)).fetchone()[0]
        store.conn.execute('INSERT INTO sync_outbox VALUES(?,?,?,?)',(store.owner_id,epoch,scope,entity_id))
        return epoch


@dataclass(frozen=True)
class ConfigSnapshot:
    snapshot_id: str
    epoch: int
    digest: str
    chunks: tuple[ConfigChunk,...]


def capture_configuration(store,through_epoch,*,fixture=False,now=None,policy_provider=None,project_reference=None):
    from clipintel.management.service import ManagementService
    manager=ManagementService(store)
    with store.transaction():
        state=store.conn.execute('SELECT epoch FROM sync_config_state WHERE owner_id=?',(store.owner_id,)).fetchone()
        epoch=state[0] if state else 0
        if type(through_epoch) is not int or through_epoch!=epoch:raise ValueError('Configuration epoch changed')
        records=[]
        for kind,fields in CONFIG_FIELDS.items():
            if kind not in ('groups','creators','platforms','sources'):continue
            for row in store.conn.execute(f'SELECT id FROM {kind} WHERE owner_id=? ORDER BY id',(store.owner_id,)):
                value=manager.get(kind,row['id'])
                data={k:value[k] for k in fields if k in value}
                if kind=='sources':
                    data['associations']=[{k:r[k] for k in ('kind','target_id','active','revision')} for r in value['associations']]
                    for association in data['associations']:association['active']=bool(association['active'])
                    # Only status, not arbitrary rights evidence/text, is mirrored.
                    data['permissions']=value['permissions']
                records.append({'kind':kind,'data':data})
        settings=store.conn.execute("SELECT value FROM settings WHERE owner_id=? AND key='discovery'",(store.owner_id,)).fetchone()
        if settings:
            value=json.loads(settings[0]);records.append({'kind':'discovery_settings','data':{k:value[k] for k in CONFIG_FIELDS['discovery_settings'] if k in value}})
        from clipintel.discovery.store import DiscoveryStore
        from clipintel.discovery.models import stamp,utc
        discovery=DiscoveryStore(store,provenance='fixture' if fixture else 'provider');now=utc(now or datetime.now(timezone.utc))
        for account in store.conn.execute('SELECT * FROM provider_accounts WHERE owner_id=? ORDER BY id',(store.owner_id,)):
            if (account['provenance']=='fixture')!=fixture:continue
            bindings=discovery.eligible_bindings(account['id'])
            if not bindings:continue
            namespace=account['adapter_namespace'];policy=policy_provider(namespace) if policy_provider else None
            if not fixture and (not policy or not policy['allowed']):continue
            checked=utc(account['observed_at'] or account['checked_at'])
            expiry=checked+timedelta(hours=720 if namespace=='youtube' else 24)
            if expiry<=now:continue
            checkpoint={}
            if namespace=='youtube':
                channel=store.conn.execute('SELECT * FROM youtube_channels WHERE owner_id=? AND account_id=?',(store.owner_id,account['id'])).fetchone()
                if not channel or utc(channel['expires_at'])<=now:continue
                checkpoint={'uploads_playlist_id':channel['uploads_playlist_id']};expiry=min(expiry,utc(channel['expires_at']))
            data={'account_id':account['id'],'namespace':namespace,'provider_account_id':account['provider_account_id'],
                'config_generation':discovery.configuration_generation(account['id']),'policy_generation':policy['generation'] if policy else 'fixture-v1',
                'policy_expires_at':stamp(policy['expires_at'] if policy else expiry),'observed_at':stamp(checked),'expires_at':stamp(expiry),
                'provenance':account['provenance'],'enabled':not discovery.settings()['paused'],'interval_seconds':discovery.interval(account['id']) or 900,
                'checkpoint':checkpoint,'project_reference':project_reference if namespace=='youtube' else 'twitch-client' if namespace=='twitch' else None,
                'binding_ids':[b['id'] for b,_ in bindings],'source_ids':[b['source_id'] for b,_ in bindings],
                'metrics_permitted':namespace=='twitch' and (fixture or policy.get('metrics',False)),
                'ranking_permitted':namespace=='twitch' and (fixture or policy.get('ranking',False))}
            records.append({'kind':'monitor_accounts','data':data})
        # Hash precisely the typed representation that is sent, including defaults.
        adapter=TypeAdapter(ConfigRecord)
        records=[adapter.validate_python(record).model_dump(mode='json') for record in records]
        digest=hashlib.sha256(canonical(records)).hexdigest()
        snapshot_id=str(uuid5(UUID(store.owner_id),f'{epoch}:{digest}'))
        groups=[];batch=[]
        for record in records:
            if batch and (len(batch)>=50 or len(canonical([*batch,record]))>60000):groups.append(batch);batch=[]
            if len(canonical(record))>60000:raise ValueError('Configuration record exceeds chunk budget')
            batch.append(record)
        if batch or not groups:groups.append(batch)
        chunks=tuple(ConfigChunk(snapshot_id=snapshot_id,owner_id=store.owner_id,epoch=epoch,index=i,total=len(groups),digest=digest,records=group)
            for i,group in enumerate(groups))
        return ConfigSnapshot(snapshot_id,epoch,digest,chunks)
