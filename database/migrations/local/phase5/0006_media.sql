-- Local-only media state. No source, permission, root or external tool is enabled.
CREATE TABLE media_roots (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), root_path TEXT NOT NULL,
 root_identity TEXT NOT NULL, journal_id TEXT NOT NULL, journal_generation INTEGER NOT NULL DEFAULT 0 CHECK(journal_generation>=0),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0), UNIQUE(owner_id,id), UNIQUE(owner_id,root_path)
);
CREATE TABLE media_jobs (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), source_id TEXT NOT NULL,
 manual_link_id TEXT, selection_id TEXT, mechanism TEXT NOT NULL, usage_scope TEXT NOT NULL,
 operation_key TEXT NOT NULL, payload_digest TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'queued' CHECK(state IN ('queued','running','paused','succeeded','failed','cancelled')),
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0), attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 5),
 lease_owner TEXT, lease_until TEXT, fence INTEGER NOT NULL DEFAULT 0 CHECK(fence>=0),
 created_at TEXT NOT NULL, error_code TEXT,
 UNIQUE(owner_id,id), UNIQUE(owner_id,operation_key),
 FOREIGN KEY(owner_id,source_id) REFERENCES sources(owner_id,id),
 FOREIGN KEY(owner_id,manual_link_id) REFERENCES manual_links(owner_id,id),
 FOREIGN KEY(owner_id,selection_id,manual_link_id) REFERENCES manual_segments(owner_id,id,link_id),
 CHECK(selection_id IS NULL OR manual_link_id IS NOT NULL)
);
CREATE TABLE media_reservations (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, job_id TEXT NOT NULL, root_id TEXT NOT NULL,
 max_bytes INTEGER NOT NULL CHECK(typeof(max_bytes)='integer' AND max_bytes>0),
 used_bytes INTEGER NOT NULL DEFAULT 0 CHECK(typeof(used_bytes)='integer' AND used_bytes BETWEEN 0 AND max_bytes),
 state TEXT NOT NULL DEFAULT 'reserved' CHECK(state IN ('reserved','committed','released')),
 UNIQUE(owner_id,id), UNIQUE(owner_id,job_id),
 FOREIGN KEY(owner_id,job_id) REFERENCES media_jobs(owner_id,id),
 FOREIGN KEY(owner_id,root_id) REFERENCES media_roots(owner_id,id)
);
CREATE INDEX media_reserved_root ON media_reservations(owner_id,root_id,state);
CREATE TABLE media_assets (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, root_id TEXT NOT NULL, sha256 TEXT NOT NULL CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
 byte_size INTEGER NOT NULL CHECK(typeof(byte_size)='integer' AND byte_size>0), relative_path TEXT NOT NULL,
 state TEXT NOT NULL DEFAULT 'present' CHECK(state IN ('present','missing','quarantined')),
 protected INTEGER NOT NULL DEFAULT 0 CHECK(protected IN (0,1)), revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 UNIQUE(owner_id,id), UNIQUE(owner_id,sha256), UNIQUE(owner_id,root_id,relative_path),
 FOREIGN KEY(owner_id,root_id) REFERENCES media_roots(owner_id,id)
);
CREATE TABLE media_clips (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, job_id TEXT NOT NULL, input_asset_id TEXT NOT NULL,
 selection_key TEXT NOT NULL, start_ms INTEGER NOT NULL CHECK(typeof(start_ms)='integer' AND start_ms>=0),
 end_ms INTEGER NOT NULL CHECK(typeof(end_ms)='integer' AND end_ms>start_ms),
 creator_label TEXT NOT NULL, storage_label TEXT NOT NULL, discovered_at TEXT NOT NULL,
 discovery_date TEXT NOT NULL, discovery_time TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 UNIQUE(owner_id,id), UNIQUE(owner_id,input_asset_id,selection_key),
 FOREIGN KEY(owner_id,job_id) REFERENCES media_jobs(owner_id,id),
 FOREIGN KEY(owner_id,input_asset_id) REFERENCES media_assets(owner_id,id)
);
CREATE TABLE media_clip_files (
 owner_id TEXT NOT NULL, clip_id TEXT NOT NULL, asset_id TEXT NOT NULL,
 role TEXT NOT NULL CHECK(role IN ('source','final')), revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 PRIMARY KEY(owner_id,clip_id,role),
 FOREIGN KEY(owner_id,clip_id) REFERENCES media_clips(owner_id,id),
 FOREIGN KEY(owner_id,asset_id) REFERENCES media_assets(owner_id,id)
);
CREATE TABLE media_tombstones (
 owner_id TEXT NOT NULL, root_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('asset','date')),
 target_key TEXT NOT NULL, generation INTEGER NOT NULL CHECK(generation>0),
 PRIMARY KEY(owner_id,root_id,kind,target_key), FOREIGN KEY(owner_id,root_id) REFERENCES media_roots(owner_id,id)
);
CREATE TABLE media_decisions (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, clip_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('screening','review','render')), policy_version TEXT NOT NULL,
 outcome TEXT NOT NULL, details TEXT NOT NULL, created_at TEXT NOT NULL,
 UNIQUE(owner_id,id), FOREIGN KEY(owner_id,clip_id) REFERENCES media_clips(owner_id,id)
);
