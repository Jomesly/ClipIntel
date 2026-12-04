-- Additive metadata only: no configured sources, accounts, media or secrets.
ALTER TABLE discovery_schedules ADD COLUMN strategy TEXT NOT NULL DEFAULT 'time-window';
ALTER TABLE provider_accounts ADD COLUMN observed_at TEXT;
ALTER TABLE provider_accounts ADD COLUMN expires_at TEXT;
ALTER TABLE source_bindings ADD COLUMN observed_at TEXT;
ALTER TABLE source_bindings ADD COLUMN expires_at TEXT;
ALTER TABLE processing_jobs ADD COLUMN observed_at TEXT;
ALTER TABLE processing_jobs ADD COLUMN expires_at TEXT;
ALTER TABLE monitoring_runs ADD COLUMN observed_at TEXT;
ALTER TABLE monitoring_runs ADD COLUMN expires_at TEXT;
CREATE INDEX discovery_strategy_due ON discovery_schedules(owner_id,strategy,next_due,account_id);
-- Composite identities let optional adapters enforce same-owner account/source
-- consistency without rebuilding the applied Phase 1/2 tables.
CREATE UNIQUE INDEX source_owner_platform_identity ON sources(owner_id,id,platform_id);
CREATE UNIQUE INDEX account_owner_namespace_identity ON provider_accounts(owner_id,id,adapter_namespace);
CREATE UNIQUE INDEX content_owner_account_namespace ON content_items(owner_id,id,account_id,adapter_namespace);
CREATE UNIQUE INDEX job_owner_account_identity ON processing_jobs(owner_id,id,account_id);

CREATE TABLE manual_links (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), platform_id TEXT, source_id TEXT,
 url TEXT NOT NULL, canonical_identity TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
 discovered_at TEXT NOT NULL, discovery_date TEXT NOT NULL, discovery_time TEXT NOT NULL,
 priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('high','normal','low')),
 acquisition_status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK(acquisition_status IN ('UNKNOWN','VERIFIED','DENIED')),
 usage_status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK(usage_status IN ('UNKNOWN','VERIFIED','DENIED')),
 origin TEXT NOT NULL CHECK(origin IN ('user','fixture')), revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 UNIQUE(owner_id,id), UNIQUE(owner_id,id,origin), UNIQUE(owner_id,canonical_identity),
 FOREIGN KEY(owner_id,platform_id) REFERENCES platforms(owner_id,id),
 FOREIGN KEY(owner_id,source_id,platform_id) REFERENCES sources(owner_id,id,platform_id),
 CHECK(source_id IS NULL OR platform_id IS NOT NULL)
);
CREATE TABLE manual_link_creators (
 owner_id TEXT NOT NULL, link_id TEXT NOT NULL, creator_id TEXT NOT NULL,
 PRIMARY KEY(owner_id,link_id,creator_id),
 FOREIGN KEY(owner_id,link_id) REFERENCES manual_links(owner_id,id),
 FOREIGN KEY(owner_id,creator_id) REFERENCES creators(owner_id,id)
);
CREATE TABLE manual_link_groups (
 owner_id TEXT NOT NULL, link_id TEXT NOT NULL, group_id TEXT NOT NULL,
 PRIMARY KEY(owner_id,link_id,group_id),
 FOREIGN KEY(owner_id,link_id) REFERENCES manual_links(owner_id,id),
 FOREIGN KEY(owner_id,group_id) REFERENCES groups(owner_id,id)
);
CREATE TABLE manual_segments (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, link_id TEXT NOT NULL, start_ms INTEGER, end_ms INTEGER,
 selection_method TEXT NOT NULL CHECK(selection_method IN ('human-selected','user-url')),
 origin TEXT NOT NULL CHECK(origin IN ('user','fixture')), revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 created_at TEXT NOT NULL,
 UNIQUE(owner_id,id), UNIQUE(owner_id,id,link_id),
 FOREIGN KEY(owner_id,link_id,origin) REFERENCES manual_links(owner_id,id,origin),
 CHECK(start_ms IS NULL OR (typeof(start_ms)='integer' AND start_ms BETWEEN 0 AND 9007199254740991)),
 CHECK(end_ms IS NULL OR (typeof(end_ms)='integer' AND end_ms BETWEEN 0 AND 9007199254740991)),
 CHECK(end_ms IS NULL OR (start_ms IS NOT NULL AND end_ms>start_ms))
);
CREATE UNIQUE INDEX manual_segment_exact_bounds ON manual_segments(owner_id,link_id,COALESCE(start_ms,-1),COALESCE(end_ms,-1));
CREATE TABLE manual_content_references (
 owner_id TEXT NOT NULL, link_id TEXT NOT NULL, content_id TEXT NOT NULL,
 PRIMARY KEY(owner_id,link_id),
 FOREIGN KEY(owner_id,link_id) REFERENCES manual_links(owner_id,id),
 FOREIGN KEY(owner_id,content_id) REFERENCES content_items(owner_id,id)
);
CREATE TABLE manual_operations (
 owner_id TEXT NOT NULL, idempotency_key TEXT NOT NULL CHECK(length(idempotency_key) BETWEEN 1 AND 200),
 payload_digest TEXT NOT NULL, link_id TEXT NOT NULL, segment_id TEXT, result_json TEXT,
 created_at TEXT NOT NULL,
 PRIMARY KEY(owner_id,idempotency_key),
 FOREIGN KEY(owner_id,link_id) REFERENCES manual_links(owner_id,id),
 FOREIGN KEY(owner_id,segment_id,link_id) REFERENCES manual_segments(owner_id,id,link_id)
);
CREATE INDEX manual_discovery ON manual_links(owner_id,discovered_at DESC,id DESC);
CREATE INDEX manual_source ON manual_links(owner_id,source_id,discovered_at DESC,id DESC);
CREATE INDEX manual_creator ON manual_link_creators(owner_id,creator_id,link_id);
CREATE INDEX manual_group ON manual_link_groups(owner_id,group_id,link_id);

CREATE TABLE youtube_channels (
 owner_id TEXT NOT NULL, account_id TEXT NOT NULL,
 adapter_namespace TEXT NOT NULL DEFAULT 'youtube' CHECK(adapter_namespace='youtube'),
 uploads_playlist_id TEXT NOT NULL, observed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
 policy_version TEXT NOT NULL, provenance TEXT NOT NULL CHECK(provenance IN ('provider','fixture')),
 PRIMARY KEY(owner_id,account_id), UNIQUE(owner_id,account_id,adapter_namespace),
 FOREIGN KEY(owner_id,account_id,adapter_namespace) REFERENCES provider_accounts(owner_id,id,adapter_namespace)
);
CREATE TABLE youtube_video_details (
 owner_id TEXT NOT NULL, content_id TEXT NOT NULL, account_id TEXT NOT NULL,
 adapter_namespace TEXT NOT NULL DEFAULT 'youtube' CHECK(adapter_namespace='youtube'),
 playlist_item_id TEXT, playlist_id TEXT, playlist_added_at TEXT,
 reported_live_state TEXT, actual_start TEXT, actual_end TEXT, privacy_status TEXT, upload_status TEXT,
 observed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
 provenance TEXT NOT NULL CHECK(provenance IN ('provider','fixture')),
 PRIMARY KEY(owner_id,content_id),
 FOREIGN KEY(owner_id,content_id,account_id,adapter_namespace) REFERENCES content_items(owner_id,id,account_id,adapter_namespace),
 FOREIGN KEY(owner_id,account_id,adapter_namespace) REFERENCES youtube_channels(owner_id,account_id,adapter_namespace)
);
CREATE TABLE youtube_upload_scans (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, account_id TEXT NOT NULL, job_id TEXT NOT NULL,
 adapter_namespace TEXT NOT NULL DEFAULT 'youtube' CHECK(adapter_namespace='youtube'),
 mode TEXT NOT NULL CHECK(mode IN ('head','backfill')), next_page_token TEXT,
 seen_tokens TEXT NOT NULL DEFAULT '[]', page_count INTEGER NOT NULL DEFAULT 0 CHECK(page_count>=0),
 item_count INTEGER NOT NULL DEFAULT 0 CHECK(item_count>=0), head_anchor TEXT,
 state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','partial','complete','coverage_gap')),
 started_at TEXT NOT NULL, last_commit_at TEXT, coverage TEXT NOT NULL DEFAULT 'partial', gap_reason TEXT,
 expires_at TEXT NOT NULL, reset_count INTEGER NOT NULL DEFAULT 0 CHECK(reset_count>=0),
 overlap_pages INTEGER NOT NULL DEFAULT 0 CHECK(overlap_pages>=0),
 UNIQUE(owner_id,id),
 FOREIGN KEY(owner_id,account_id,adapter_namespace) REFERENCES provider_accounts(owner_id,id,adapter_namespace),
 FOREIGN KEY(owner_id,job_id,account_id) REFERENCES processing_jobs(owner_id,id,account_id)
);
CREATE INDEX youtube_scan_account_state ON youtube_upload_scans(owner_id,account_id,state,started_at);
CREATE INDEX youtube_details_expiry ON youtube_video_details(owner_id,expires_at);

CREATE TABLE provider_quota_days (
 owner_id TEXT NOT NULL REFERENCES users(id), provider TEXT NOT NULL, project_reference TEXT NOT NULL,
 quota_day TEXT NOT NULL, bucket TEXT NOT NULL, reserved_units INTEGER NOT NULL DEFAULT 0 CHECK(reserved_units>=0),
 attempted_units INTEGER NOT NULL DEFAULT 0 CHECK(attempted_units>=0), revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 PRIMARY KEY(owner_id,provider,project_reference,quota_day,bucket)
);
CREATE TABLE provider_quota_reservations (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, provider TEXT NOT NULL, project_reference TEXT NOT NULL,
 quota_day TEXT NOT NULL, bucket TEXT NOT NULL, endpoint TEXT NOT NULL, units INTEGER NOT NULL CHECK(units>0),
 state TEXT NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','attempted','finished','released')),
 created_at TEXT NOT NULL, attempted_at TEXT, finished_at TEXT, outcome_code TEXT,
 UNIQUE(owner_id,id),
 FOREIGN KEY(owner_id,provider,project_reference,quota_day,bucket)
 REFERENCES provider_quota_days(owner_id,provider,project_reference,quota_day,bucket)
);
CREATE INDEX provider_quota_reservation_day ON provider_quota_reservations(owner_id,provider,project_reference,quota_day,bucket,state);
