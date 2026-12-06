-- Additive Phase 5 local import profiles, private-backing scope and logical associations.
-- No source, root, permission or external tool is enabled.
CREATE TABLE local_import_profiles (
 id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL REFERENCES users(id),
 label TEXT NOT NULL,
 import_root_path TEXT NOT NULL,
 import_root_identity TEXT NOT NULL,
 entity_kind TEXT NOT NULL CHECK(entity_kind IN ('creator','group')),
 entity_id TEXT NOT NULL,
 attribution_kind TEXT NOT NULL DEFAULT 'creator' CHECK(attribution_kind IN ('creator','group')),
 creator_ids TEXT NOT NULL DEFAULT '[]',
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
 deactivated_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 created_at TEXT NOT NULL,
 UNIQUE(owner_id,id),
 UNIQUE(owner_id,label),
 CHECK(attribution_kind!='group' OR entity_kind='group'),
 FOREIGN KEY(owner_id,entity_kind,entity_id) REFERENCES storage_labels(owner_id,entity_kind,entity_id)
);

CREATE TABLE local_profile_evidence (
 id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL,
 profile_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('acquisition','usage')),
 status TEXT NOT NULL CHECK(status IN ('UNKNOWN','VERIFIED','DENIED')),
 mechanism TEXT NOT NULL DEFAULT '',
 scope TEXT NOT NULL DEFAULT '',
 evidence_reference TEXT NOT NULL DEFAULT '',
 checked_at TEXT NOT NULL,
 expires_at TEXT,
 revoked_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 UNIQUE(owner_id,id),
 CHECK(status!='VERIFIED' OR (mechanism!='' AND scope!='' AND evidence_reference!='')),
 FOREIGN KEY(owner_id,profile_id) REFERENCES local_import_profiles(owner_id,id)
);
CREATE INDEX local_profile_evidence_lookup ON local_profile_evidence(owner_id,profile_id,kind,revision DESC);

ALTER TABLE media_assets ADD COLUMN storage_scope TEXT NOT NULL DEFAULT 'visible' CHECK(storage_scope IN ('visible','private_backing'));
ALTER TABLE media_assets ADD COLUMN origin TEXT NOT NULL DEFAULT 'user' CHECK(origin IN ('user','fixture'));

-- Preserve any existing v6 rows while upgrading media_jobs to bind EITHER source_id OR local_profile_id
-- without leaving rewritten child foreign keys pointing at a temporary table name.
CREATE TEMP TABLE _p5_jobs AS SELECT * FROM media_jobs;
CREATE TEMP TABLE _p5_reservations AS SELECT * FROM media_reservations;
CREATE TEMP TABLE _p5_clips AS SELECT * FROM media_clips;
CREATE TEMP TABLE _p5_clip_files AS SELECT * FROM media_clip_files;
CREATE TEMP TABLE _p5_decisions AS SELECT * FROM media_decisions;

DROP TABLE media_decisions;
DROP TABLE media_clip_files;
DROP TABLE media_clips;
DROP TABLE media_reservations;
DROP TABLE media_jobs;

CREATE TABLE media_jobs (
 id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL REFERENCES users(id),
 source_id TEXT,
 local_profile_id TEXT,
 manual_link_id TEXT,
 selection_id TEXT,
 mechanism TEXT NOT NULL,
 usage_scope TEXT NOT NULL,
 operation_key TEXT NOT NULL,
 payload_digest TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','running','paused','succeeded','failed','cancelled')),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 5),
 lease_owner TEXT,
 lease_until TEXT,
 fence INTEGER NOT NULL DEFAULT 0 CHECK(fence>=0),
 created_at TEXT NOT NULL,
 error_code TEXT,
 origin TEXT NOT NULL DEFAULT 'user' CHECK(origin IN ('user','fixture')),
 result_json TEXT,
 UNIQUE(owner_id,id),
 UNIQUE(owner_id,operation_key),
 FOREIGN KEY(owner_id,source_id) REFERENCES sources(owner_id,id),
 FOREIGN KEY(owner_id,local_profile_id) REFERENCES local_import_profiles(owner_id,id),
 FOREIGN KEY(owner_id,manual_link_id) REFERENCES manual_links(owner_id,id),
 FOREIGN KEY(owner_id,selection_id,manual_link_id) REFERENCES manual_segments(owner_id,id,link_id),
 CHECK((source_id IS NOT NULL AND local_profile_id IS NULL) OR (source_id IS NULL AND local_profile_id IS NOT NULL)),
 CHECK(selection_id IS NULL OR manual_link_id IS NOT NULL)
);

CREATE TABLE media_reservations (
 id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL,
 job_id TEXT NOT NULL,
 root_id TEXT NOT NULL,
 max_bytes INTEGER NOT NULL CHECK(typeof(max_bytes)='integer' AND max_bytes>0),
 used_bytes INTEGER NOT NULL DEFAULT 0 CHECK(typeof(used_bytes)='integer' AND used_bytes BETWEEN 0 AND max_bytes),
 state TEXT NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','committed','released')),
 UNIQUE(owner_id,id),
 UNIQUE(owner_id,job_id),
 FOREIGN KEY(owner_id,job_id) REFERENCES media_jobs(owner_id,id),
 FOREIGN KEY(owner_id,root_id) REFERENCES media_roots(owner_id,id)
);
CREATE INDEX media_reserved_root ON media_reservations(owner_id,root_id,state);

CREATE TABLE media_clips (
 id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL,
 job_id TEXT NOT NULL,
 input_asset_id TEXT NOT NULL,
 selection_key TEXT NOT NULL,
 start_ms INTEGER NOT NULL CHECK(typeof(start_ms)='integer' AND start_ms>=0),
 end_ms INTEGER NOT NULL CHECK(typeof(end_ms)='integer' AND end_ms>start_ms),
 creator_label TEXT NOT NULL,
 creator_labels_json TEXT NOT NULL DEFAULT '[]',
 storage_label TEXT NOT NULL,
 discovered_at TEXT NOT NULL,
 discovery_date TEXT NOT NULL,
 discovery_time TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 UNIQUE(owner_id,id),
 UNIQUE(owner_id,input_asset_id,selection_key),
 FOREIGN KEY(owner_id,job_id) REFERENCES media_jobs(owner_id,id),
 FOREIGN KEY(owner_id,input_asset_id) REFERENCES media_assets(owner_id,id)
);

CREATE TABLE media_clip_files (
 owner_id TEXT NOT NULL,
 clip_id TEXT NOT NULL,
 asset_id TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('source','final')),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 PRIMARY KEY(owner_id,clip_id,role),
 FOREIGN KEY(owner_id,clip_id) REFERENCES media_clips(owner_id,id),
 FOREIGN KEY(owner_id,asset_id) REFERENCES media_assets(owner_id,id)
);

CREATE TABLE media_decisions (
 id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL,
 clip_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('screening','review','render')),
 policy_version TEXT NOT NULL,
 outcome TEXT NOT NULL,
 details TEXT NOT NULL,
 created_at TEXT NOT NULL,
 UNIQUE(owner_id,id),
 FOREIGN KEY(owner_id,clip_id) REFERENCES media_clips(owner_id,id)
);

INSERT INTO media_jobs(id,owner_id,source_id,local_profile_id,manual_link_id,selection_id,mechanism,usage_scope,operation_key,payload_digest,state,revision,attempts,lease_owner,lease_until,fence,created_at,error_code,origin,result_json)
 SELECT id,owner_id,source_id,NULL,manual_link_id,selection_id,mechanism,usage_scope,operation_key,payload_digest,state,revision,attempts,lease_owner,lease_until,fence,created_at,error_code,'user',NULL FROM _p5_jobs;
INSERT INTO media_reservations SELECT * FROM _p5_reservations;
INSERT INTO media_clips(id,owner_id,job_id,input_asset_id,selection_key,start_ms,end_ms,creator_label,creator_labels_json,storage_label,discovered_at,discovery_date,discovery_time,revision)
 SELECT id,owner_id,job_id,input_asset_id,selection_key,start_ms,end_ms,creator_label,'[]',storage_label,discovered_at,discovery_date,discovery_time,revision FROM _p5_clips;
INSERT INTO media_clip_files SELECT * FROM _p5_clip_files;
INSERT INTO media_decisions SELECT * FROM _p5_decisions;

DROP TABLE _p5_decisions;
DROP TABLE _p5_clip_files;
DROP TABLE _p5_clips;
DROP TABLE _p5_reservations;
DROP TABLE _p5_jobs;

CREATE TABLE media_candidate_assets (
 id TEXT PRIMARY KEY,
 owner_id TEXT NOT NULL REFERENCES users(id),
 asset_id TEXT NOT NULL,
 clip_id TEXT,
 manual_link_id TEXT,
 campaign_key TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL,
 UNIQUE(owner_id,id),
 FOREIGN KEY(owner_id,asset_id) REFERENCES media_assets(owner_id,id),
 FOREIGN KEY(owner_id,clip_id) REFERENCES media_clips(owner_id,id),
 FOREIGN KEY(owner_id,manual_link_id) REFERENCES manual_links(owner_id,id)
);
CREATE UNIQUE INDEX media_candidate_asset_unique ON media_candidate_assets(owner_id,asset_id,COALESCE(clip_id,''),COALESCE(manual_link_id,''),campaign_key);
