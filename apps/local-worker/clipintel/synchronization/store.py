"""Owner-scoped durable synchronization state, composed in existing transactions."""
from datetime import datetime,timezone
from clipintel.discovery.models import stamp


class SyncStore:
    def __init__(self,management_store):
        self.store=management_store
        self.db=management_store.conn
        self.owner=management_store.owner_id

    def capacity(self,reservation_bytes):
        from clipintel.discovery.store import DiscoveryStore
        return DiscoveryStore(self.store).capacity(reservation=reservation_bytes)

    def authority(self,account_id):
        row=self.db.execute('SELECT * FROM sync_authorities WHERE owner_id=? AND account_id=?',(self.owner,account_id)).fetchone()
        return dict(row) if row else {'authority':'local','generation':0,'account_id':account_id}

    def cursor(self,scope_id):
        row=self.db.execute('SELECT stream_epoch,cursor FROM sync_cursors WHERE owner_id=? AND scope_id=?',(self.owner,scope_id)).fetchone()
        return tuple(row) if row else (None,0)

    def check_scope(self,scope_id,namespace,account_id,policy_generation,provenance):
        row=self.db.execute('SELECT namespace,account_id,policy_generation,provenance FROM sync_cursors WHERE owner_id=? AND scope_id=?',(self.owner,scope_id)).fetchone()
        if row and tuple(row)!=(namespace,account_id,policy_generation,provenance):raise ValueError('Synchronization scope identity changed')

    def status(self):
        connection=self.db.execute('SELECT * FROM sync_connections WHERE owner_id=? LIMIT 1',(self.owner,)).fetchone()
        state=self.db.execute('SELECT epoch,ack_epoch FROM sync_config_state WHERE owner_id=?',(self.owner,)).fetchone()
        return {'state':'disabled' if not connection or not connection['enabled'] else 'paused' if connection['paused'] else 'blocked',
            'revision':connection['revision'] if connection else 1,
            'last_success':connection['last_success'] if connection else None,
            'last_error':connection['last_error'] if connection else None,
            'pending_config':state['epoch']-state['ack_epoch'] if state else 0,
            'pending_ack':self.db.execute('SELECT count(*) FROM sync_inbox WHERE owner_id=? AND acked=0',(self.owner,)).fetchone()[0]}

    def record_page(self,scope_id,epoch,after,next_cursor,digest,*,expires_at,namespace,account_id=None,policy_generation='',provenance='fixture',acquired_at=None):
        with self.store.transaction():
            self.check_scope(scope_id,namespace,account_id,policy_generation,provenance)
            row=self.db.execute('SELECT digest,next_cursor FROM sync_inbox WHERE owner_id=? AND scope_id=? AND stream_epoch=? AND after_cursor=?',
                (self.owner,scope_id,epoch,after)).fetchone()
            if row:
                if row['digest']!=digest or row['next_cursor']!=next_cursor:raise ValueError('Mutated synchronization receipt')
                return False
            current_epoch,current=self.cursor(scope_id)
            if (current_epoch is not None and current_epoch!=epoch) or current!=after:raise ValueError('Synchronization cursor conflict')
            self.capacity(8192)
            acquired_at=stamp(acquired_at or datetime.now(timezone.utc));expires_at=stamp(expires_at)
            self.db.execute('INSERT INTO sync_cursors(owner_id,scope_id,stream_epoch,cursor,namespace,account_id,policy_generation,acquired_at,expires_at,provenance) '
                'VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(owner_id,scope_id) DO UPDATE SET cursor=excluded.cursor,acquired_at=excluded.acquired_at,expires_at=excluded.expires_at',
                (self.owner,scope_id,epoch,next_cursor,namespace,account_id,policy_generation,acquired_at,expires_at,provenance))
            self.db.execute('INSERT INTO sync_inbox(owner_id,scope_id,stream_epoch,after_cursor,next_cursor,digest,namespace,account_id,acquired_at,expires_at,provenance) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (self.owner,scope_id,epoch,after,next_cursor,digest,namespace,account_id,acquired_at,expires_at,provenance))
            return True
