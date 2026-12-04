CREATE TABLE provider_accounts (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), adapter_namespace TEXT NOT NULL,
 provider_account_id TEXT NOT NULL, login TEXT NOT NULL, display_name TEXT NOT NULL,
 checked_at TEXT NOT NULL, availability TEXT NOT NULL DEFAULT 'available',
 provenance TEXT NOT NULL DEFAULT 'provider' CHECK(provenance IN ('provider','fixture')),
 UNIQUE(owner_id,id), UNIQUE(owner_id,adapter_namespace,provider_account_id)
);
CREATE TABLE source_bindings (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, source_id TEXT NOT NULL, account_id TEXT NOT NULL,
 identity_digest TEXT NOT NULL, source_revision INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
 valid_from TEXT NOT NULL, valid_to TEXT,
 provenance TEXT NOT NULL DEFAULT 'provider' CHECK(provenance IN ('provider','fixture')),
 UNIQUE(owner_id,id), FOREIGN KEY(owner_id,source_id) REFERENCES sources(owner_id,id),
 FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id)
);
CREATE UNIQUE INDEX binding_current ON source_bindings(owner_id,source_id) WHERE valid_to IS NULL;
CREATE TABLE discovery_schedules (
 owner_id TEXT NOT NULL, account_id TEXT NOT NULL, next_due TEXT NOT NULL, last_attempt TEXT, last_success TEXT,
 last_error TEXT, generation INTEGER NOT NULL DEFAULT 1, daily_rescan_at TEXT, blocked_code TEXT,
 PRIMARY KEY(owner_id,account_id), FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id)
);
CREATE TABLE processing_jobs (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, account_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'discovery',
 idempotency_key TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','running','complete','failed','cancelled')),
 attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT NOT NULL, lease_owner TEXT, lease_until TEXT, fence INTEGER NOT NULL DEFAULT 0,
 configuration_generation TEXT NOT NULL DEFAULT '', error_code TEXT, created_at TEXT NOT NULL, completed_at TEXT,
 UNIQUE(owner_id,id), UNIQUE(owner_id,idempotency_key),
 FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id)
);
CREATE UNIQUE INDEX one_open_discovery_job ON processing_jobs(owner_id,account_id,kind) WHERE state IN ('pending','running');
CREATE TABLE discovery_windows (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, job_id TEXT NOT NULL, parent_id TEXT,
 started_at TEXT NOT NULL, ended_at TEXT NOT NULL, cursor TEXT, seen_cursors TEXT NOT NULL DEFAULT '[]',
 page_count INTEGER NOT NULL DEFAULT 0, item_count INTEGER NOT NULL DEFAULT 0, reset_count INTEGER NOT NULL DEFAULT 0,
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','partial','complete','split','coverage_gap')),
 UNIQUE(owner_id,id), UNIQUE(owner_id,job_id,started_at,ended_at),
 FOREIGN KEY(owner_id,job_id) REFERENCES processing_jobs(owner_id,id),
 FOREIGN KEY(owner_id,parent_id) REFERENCES discovery_windows(owner_id,id), CHECK(ended_at>started_at)
);
CREATE TABLE monitoring_runs (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, account_id TEXT NOT NULL, job_id TEXT NOT NULL,
 started_at TEXT NOT NULL, ended_at TEXT, outcome TEXT NOT NULL, request_count INTEGER NOT NULL DEFAULT 0,
 item_count INTEGER NOT NULL DEFAULT 0, error_code TEXT, coverage TEXT NOT NULL DEFAULT 'partial',
 provenance TEXT NOT NULL DEFAULT 'provider' CHECK(provenance IN ('provider','fixture')),
 UNIQUE(owner_id,id), FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id),
 FOREIGN KEY(owner_id,job_id) REFERENCES processing_jobs(owner_id,id)
);
CREATE TABLE content_items (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, account_id TEXT NOT NULL, adapter_namespace TEXT NOT NULL,
 provider_content_id TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT,
 discovered_at TEXT NOT NULL, discovery_date TEXT NOT NULL, discovery_time TEXT NOT NULL,
 duration REAL CHECK(duration IS NULL OR duration>=0), vod_id TEXT, vod_offset REAL CHECK(vod_offset IS NULL OR vod_offset>=0),
 language TEXT, thumbnail_url TEXT, availability TEXT NOT NULL DEFAULT 'available', acquired_at TEXT NOT NULL,
 expires_at TEXT NOT NULL, refreshed_at TEXT, provenance TEXT NOT NULL DEFAULT 'provider' CHECK(provenance IN ('provider','fixture')),
 UNIQUE(owner_id,id), UNIQUE(owner_id,adapter_namespace,provider_content_id),
 FOREIGN KEY(owner_id,account_id) REFERENCES provider_accounts(owner_id,id)
);
CREATE TABLE content_source_observations (
 owner_id TEXT NOT NULL, content_id TEXT NOT NULL, binding_id TEXT NOT NULL, observed_at TEXT NOT NULL, run_id TEXT NOT NULL,
 PRIMARY KEY(owner_id,content_id,binding_id),
 FOREIGN KEY(owner_id,content_id) REFERENCES content_items(owner_id,id),
 FOREIGN KEY(owner_id,binding_id) REFERENCES source_bindings(owner_id,id),
 FOREIGN KEY(owner_id,run_id) REFERENCES monitoring_runs(owner_id,id)
);
CREATE TABLE clip_candidates (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, content_id TEXT NOT NULL,
 discovery_state TEXT NOT NULL DEFAULT 'discovered', acquisition_state TEXT NOT NULL DEFAULT 'link-only',
 screening_state TEXT NOT NULL DEFAULT 'not-evaluated', review_state TEXT NOT NULL DEFAULT 'not-started',
 render_state TEXT NOT NULL DEFAULT 'not-started', publication_state TEXT NOT NULL DEFAULT 'not-started',
 official_outcome TEXT NOT NULL DEFAULT 'not-evaluated', revision INTEGER NOT NULL DEFAULT 1,
 queue_score REAL, queue_velocity REAL,
 UNIQUE(owner_id,id), UNIQUE(owner_id,content_id),
 FOREIGN KEY(owner_id,content_id) REFERENCES content_items(owner_id,id)
);
CREATE TABLE metric_snapshots (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, content_id TEXT NOT NULL, run_id TEXT NOT NULL,
 observed_at TEXT NOT NULL, view_count INTEGER NOT NULL CHECK(view_count>=0), policy_version TEXT NOT NULL,
 UNIQUE(owner_id,id), UNIQUE(owner_id,content_id,run_id),
 FOREIGN KEY(owner_id,content_id) REFERENCES content_items(owner_id,id),
 FOREIGN KEY(owner_id,run_id) REFERENCES monitoring_runs(owner_id,id)
);
CREATE TABLE ranking_results (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, candidate_id TEXT NOT NULL, version TEXT NOT NULL,
 evaluated_at TEXT NOT NULL, score REAL, coverage REAL NOT NULL CHECK(coverage>=0 AND coverage<=1),
 explanation TEXT NOT NULL, provisional INTEGER NOT NULL DEFAULT 1 CHECK(provisional=1),
 FOREIGN KEY(owner_id,candidate_id) REFERENCES clip_candidates(owner_id,id)
);
CREATE INDEX discovery_due ON discovery_schedules(owner_id,next_due,account_id);
CREATE INDEX discovery_job_due ON processing_jobs(owner_id,state,retry_at);
CREATE INDEX discovery_window_state ON discovery_windows(owner_id,job_id,state);
CREATE INDEX content_discovery ON content_items(owner_id,discovered_at DESC,id DESC);
CREATE INDEX content_expiry ON content_items(owner_id,expires_at);
CREATE INDEX content_refresh ON content_items(owner_id,account_id,created_at);
CREATE INDEX observation_binding ON content_source_observations(owner_id,binding_id,content_id);
CREATE INDEX metric_item_time ON metric_snapshots(owner_id,content_id,observed_at);
-- Reverse scanning ASC time and implicit ASC rowid satisfies both DESC terms.
CREATE INDEX ranking_candidate_time ON ranking_results(owner_id,candidate_id,evaluated_at);
-- Small derived queue keys avoid hydrating every historical JSON explanation
-- for a sorted page. The versioned ranking rows remain authoritative.
CREATE INDEX candidate_queue_score ON clip_candidates(owner_id,COALESCE(queue_score,-1) DESC);
CREATE INDEX candidate_queue_velocity ON clip_candidates(owner_id,COALESCE(queue_velocity,-1) DESC);
CREATE TRIGGER discovery_rank_insert AFTER INSERT ON ranking_results
WHEN NEW.rowid=(SELECT rowid FROM ranking_results WHERE owner_id=NEW.owner_id AND candidate_id=NEW.candidate_id
 ORDER BY evaluated_at DESC,rowid DESC LIMIT 1)
BEGIN
 UPDATE clip_candidates SET queue_score=NEW.score,queue_velocity=json_extract(NEW.explanation,'$.factors.velocity.value')
 WHERE owner_id=NEW.owner_id AND id=NEW.candidate_id;
END;
CREATE TRIGGER discovery_rank_delete AFTER DELETE ON ranking_results
BEGIN
 UPDATE clip_candidates SET
 queue_score=(SELECT score FROM ranking_results WHERE owner_id=OLD.owner_id AND candidate_id=OLD.candidate_id ORDER BY evaluated_at DESC,rowid DESC LIMIT 1),
 queue_velocity=(SELECT json_extract(explanation,'$.factors.velocity.value') FROM ranking_results WHERE owner_id=OLD.owner_id AND candidate_id=OLD.candidate_id ORDER BY evaluated_at DESC,rowid DESC LIMIT 1)
 WHERE owner_id=OLD.owner_id AND id=OLD.candidate_id;
END;
-- Cancelling a job and ending its active monitoring runs are one transaction.
CREATE TRIGGER discovery_job_cancelled AFTER UPDATE OF state ON processing_jobs
WHEN NEW.state='cancelled' AND OLD.state IS NOT NEW.state
BEGIN
 UPDATE monitoring_runs SET outcome='cancelled',ended_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),
 error_code=NEW.error_code,coverage='partial'
 WHERE owner_id=NEW.owner_id AND job_id=NEW.id AND outcome='running';
END;
-- Optional discovery integrity attaches to configuration without changing v1 CRUD/export.
CREATE TRIGGER source_identity_invalidates_binding AFTER UPDATE OF url,canonical_id,platform_id ON sources
WHEN OLD.url IS NOT NEW.url OR OLD.canonical_id IS NOT NEW.canonical_id OR OLD.platform_id IS NOT NEW.platform_id
BEGIN
 UPDATE processing_jobs SET state='cancelled',fence=fence+1,lease_owner=NULL,lease_until=NULL,error_code='identity_changed'
 WHERE owner_id=NEW.owner_id AND state IN ('pending','running') AND account_id IN
 (SELECT account_id FROM source_bindings WHERE owner_id=NEW.owner_id AND source_id=NEW.id AND valid_to IS NULL);
 UPDATE source_bindings SET valid_to=strftime('%Y-%m-%dT%H:%M:%fZ','now'),enabled=0
 WHERE owner_id=NEW.owner_id AND source_id=NEW.id AND valid_to IS NULL;
END;
CREATE TRIGGER platform_adapter_invalidates_binding AFTER UPDATE OF adapter_key ON platforms
WHEN OLD.adapter_key IS NOT NEW.adapter_key
BEGIN
 UPDATE processing_jobs SET state='cancelled',fence=fence+1,lease_owner=NULL,lease_until=NULL,error_code='adapter_changed'
 WHERE owner_id=NEW.owner_id AND state IN ('pending','running') AND account_id IN
 (SELECT b.account_id FROM source_bindings b JOIN sources s ON s.id=b.source_id AND s.owner_id=b.owner_id
 WHERE b.owner_id=NEW.owner_id AND s.platform_id=NEW.id AND b.valid_to IS NULL);
 UPDATE source_bindings SET valid_to=strftime('%Y-%m-%dT%H:%M:%fZ','now'),enabled=0
 WHERE owner_id=NEW.owner_id AND source_id IN (SELECT id FROM sources WHERE owner_id=NEW.owner_id AND platform_id=NEW.id) AND valid_to IS NULL;
END;
