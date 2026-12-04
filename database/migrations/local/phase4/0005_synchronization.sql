-- Metadata-only synchronization. No secrets, media paths or automatic enrollment.
CREATE TABLE sync_connections (
 id TEXT PRIMARY KEY,owner_id TEXT NOT NULL REFERENCES users(id),project_host TEXT NOT NULL,
 subject_reference TEXT NOT NULL,remote_epoch TEXT,enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN(0,1)),
 revision INTEGER NOT NULL DEFAULT 1,paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN(0,1)),
 last_success TEXT,last_error TEXT,next_due TEXT,UNIQUE(owner_id,id)
);
CREATE TABLE sync_config_state (
 owner_id TEXT PRIMARY KEY REFERENCES users(id),epoch INTEGER NOT NULL DEFAULT 0,ack_epoch INTEGER NOT NULL DEFAULT 0,
 CHECK(epoch>=ack_epoch AND ack_epoch>=0)
);
CREATE TABLE sync_outbox (
 owner_id TEXT NOT NULL REFERENCES users(id),epoch INTEGER NOT NULL,scope TEXT NOT NULL,entity_id TEXT NOT NULL,
 PRIMARY KEY(owner_id,epoch,scope,entity_id)
);
CREATE TABLE sync_cursors (
 owner_id TEXT NOT NULL REFERENCES users(id),scope_id TEXT NOT NULL,stream_epoch TEXT NOT NULL,cursor INTEGER NOT NULL CHECK(cursor>=0),
 namespace TEXT NOT NULL,account_id TEXT,policy_generation TEXT NOT NULL DEFAULT '',
 acquired_at TEXT NOT NULL,expires_at TEXT NOT NULL,provenance TEXT NOT NULL CHECK(provenance IN('fixture','provider')),
 PRIMARY KEY(owner_id,scope_id),FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id)
);
CREATE TABLE sync_inbox (
 owner_id TEXT NOT NULL,scope_id TEXT NOT NULL,stream_epoch TEXT NOT NULL,after_cursor INTEGER NOT NULL,next_cursor INTEGER NOT NULL,
 digest TEXT NOT NULL,namespace TEXT NOT NULL,account_id TEXT,acquired_at TEXT NOT NULL,expires_at TEXT NOT NULL,
 provenance TEXT NOT NULL CHECK(provenance IN('fixture','provider')),acked INTEGER NOT NULL DEFAULT 0 CHECK(acked IN(0,1)),
 PRIMARY KEY(owner_id,scope_id,stream_epoch,after_cursor),
 FOREIGN KEY(owner_id,scope_id) REFERENCES sync_cursors(owner_id,scope_id),
 FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id)
);
CREATE TABLE sync_authorities (
 owner_id TEXT NOT NULL,account_id TEXT NOT NULL,authority TEXT NOT NULL DEFAULT 'local' CHECK(authority IN('local','quiescing','cloud')),
 generation INTEGER NOT NULL DEFAULT 0,operation_id TEXT,target TEXT CHECK(target IN('local','cloud')),grant_until TEXT,
 checkpoint_digest TEXT NOT NULL DEFAULT '',PRIMARY KEY(owner_id,account_id),
 FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id)
);
CREATE TABLE sync_quota_bindings (
 owner_id TEXT NOT NULL REFERENCES users(id),project_reference TEXT NOT NULL,mode TEXT NOT NULL CHECK(mode IN('local','quiescing','cloud')),
 generation INTEGER NOT NULL DEFAULT 0,quota_day TEXT,spent_watermark INTEGER NOT NULL DEFAULT 0 CHECK(spent_watermark>=0),
 operation_id TEXT,PRIMARY KEY(owner_id,project_reference)
);
CREATE TABLE sync_operations (
 owner_id TEXT NOT NULL REFERENCES users(id),id TEXT NOT NULL,kind TEXT NOT NULL,request_digest TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN('pending','running','complete','failed','blocked')),
 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),max_attempts INTEGER NOT NULL DEFAULT 5 CHECK(max_attempts>0),
 retry_at TEXT NOT NULL,error_code TEXT,result TEXT,PRIMARY KEY(owner_id,id)
);
CREATE TABLE sync_aliases (
 owner_id TEXT NOT NULL,scope_id TEXT NOT NULL,remote_id TEXT NOT NULL,content_id TEXT NOT NULL,
 namespace TEXT NOT NULL,acquired_at TEXT NOT NULL,expires_at TEXT NOT NULL,event_digest TEXT NOT NULL,
 provenance TEXT NOT NULL CHECK(provenance IN('fixture','provider')),
 PRIMARY KEY(owner_id,scope_id,remote_id),FOREIGN KEY(owner_id,content_id) REFERENCES content_items(owner_id,id)
);
CREATE INDEX sync_pending ON sync_operations(owner_id,state,retry_at);
CREATE INDEX sync_receipt_expiry ON sync_inbox(owner_id,namespace,expires_at);
CREATE INDEX sync_scope_expiry ON sync_cursors(owner_id,namespace,expires_at);
CREATE INDEX sync_alias_content ON sync_aliases(owner_id,content_id);
