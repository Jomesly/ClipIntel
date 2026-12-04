CREATE TABLE users (id TEXT PRIMARY KEY);
CREATE TABLE storage_labels (
 owner_id TEXT NOT NULL REFERENCES users(id), entity_kind TEXT NOT NULL CHECK(entity_kind IN ('creator','group')),
 entity_id TEXT NOT NULL, label TEXT NOT NULL, normalized_key TEXT NOT NULL,
 PRIMARY KEY(owner_id,normalized_key), UNIQUE(owner_id,label), UNIQUE(owner_id,entity_kind,entity_id)
);
CREATE TABLE groups (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), display_name TEXT NOT NULL,
 storage_label TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), deactivated_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 UNIQUE(owner_id,id), FOREIGN KEY(owner_id,storage_label) REFERENCES storage_labels(owner_id,label)
);
CREATE TABLE creators (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), display_name TEXT NOT NULL, storage_label TEXT NOT NULL,
 aliases TEXT NOT NULL DEFAULT '[]', priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('high','normal','low')),
 language TEXT NOT NULL DEFAULT 'en', notes TEXT NOT NULL DEFAULT '', profile_label TEXT NOT NULL DEFAULT '',
 editing_preset TEXT NOT NULL DEFAULT '', monitoring_interval INTEGER CHECK(monitoring_interval>=60),
 monitoring_schedule TEXT NOT NULL DEFAULT '', primary_storage_group_id TEXT,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), deactivated_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 UNIQUE(owner_id,id), FOREIGN KEY(owner_id,storage_label) REFERENCES storage_labels(owner_id,label),
 FOREIGN KEY(owner_id,primary_storage_group_id) REFERENCES groups(owner_id,id)
);
CREATE TABLE platforms (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), display_name TEXT NOT NULL,
 adapter_key TEXT, capability TEXT NOT NULL DEFAULT 'manual-only' CHECK(capability='manual-only'),
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), deactivated_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 UNIQUE(owner_id,id)
);
CREATE TABLE sources (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), platform_id TEXT NOT NULL,
 label TEXT NOT NULL, url TEXT NOT NULL, canonical_id TEXT,
 content_type TEXT NOT NULL DEFAULT 'other', ownership TEXT NOT NULL DEFAULT 'unknown',
 priority TEXT NOT NULL DEFAULT 'normal' CHECK(priority IN ('high','normal','low')),
 monitoring_interval INTEGER CHECK(monitoring_interval>=60), last_successful_check TEXT,
 capability TEXT NOT NULL DEFAULT 'manual-only' CHECK(capability='manual-only'),
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), deactivated_at TEXT,
 revision INTEGER NOT NULL DEFAULT 1 CHECK(revision>0),
 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
 UNIQUE(owner_id,id), UNIQUE(owner_id,platform_id,url), UNIQUE(owner_id,platform_id,canonical_id),
 FOREIGN KEY(owner_id,platform_id) REFERENCES platforms(owner_id,id)
);
CREATE TABLE group_memberships (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, group_id TEXT NOT NULL, creator_id TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), revision INTEGER NOT NULL DEFAULT 1,
 valid_from TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), valid_to TEXT,
 FOREIGN KEY(owner_id,group_id) REFERENCES groups(owner_id,id),
 FOREIGN KEY(owner_id,creator_id) REFERENCES creators(owner_id,id)
);
CREATE UNIQUE INDEX membership_current ON group_memberships(owner_id,group_id,creator_id) WHERE valid_to IS NULL;
CREATE TABLE source_creators (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, source_id TEXT NOT NULL, creator_id TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), revision INTEGER NOT NULL DEFAULT 1,
 valid_from TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), valid_to TEXT,
 FOREIGN KEY(owner_id,source_id) REFERENCES sources(owner_id,id),
 FOREIGN KEY(owner_id,creator_id) REFERENCES creators(owner_id,id)
);
CREATE UNIQUE INDEX source_creator_current ON source_creators(owner_id,source_id,creator_id) WHERE valid_to IS NULL;
CREATE TABLE source_groups (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, source_id TEXT NOT NULL, group_id TEXT NOT NULL,
 active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)), revision INTEGER NOT NULL DEFAULT 1,
 valid_from TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')), valid_to TEXT,
 FOREIGN KEY(owner_id,source_id) REFERENCES sources(owner_id,id),
 FOREIGN KEY(owner_id,group_id) REFERENCES groups(owner_id,id)
);
CREATE UNIQUE INDEX source_group_current ON source_groups(owner_id,source_id,group_id) WHERE valid_to IS NULL;
CREATE TABLE permission_evidence (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, source_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('acquisition','usage')),
 status TEXT NOT NULL CHECK(status IN ('UNKNOWN','VERIFIED','DENIED')),
 mechanism TEXT NOT NULL DEFAULT '', scope TEXT NOT NULL DEFAULT '', evidence_reference TEXT NOT NULL DEFAULT '',
 checked_at TEXT NOT NULL, expires_at TEXT, revoked_at TEXT, revision INTEGER NOT NULL DEFAULT 1,
 FOREIGN KEY(owner_id,source_id) REFERENCES sources(owner_id,id)
);
CREATE TABLE audit_logs (
 id TEXT PRIMARY KEY, owner_id TEXT NOT NULL REFERENCES users(id), entity_kind TEXT NOT NULL,
 entity_id TEXT NOT NULL, revision INTEGER NOT NULL, action TEXT NOT NULL, changed_fields TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE settings (owner_id TEXT NOT NULL REFERENCES users(id), key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(owner_id,key));
CREATE INDEX groups_owner_state ON groups(owner_id,active,id);
CREATE INDEX creators_owner_state ON creators(owner_id,active,id);
CREATE INDEX platforms_owner_state ON platforms(owner_id,active,id);
CREATE INDEX sources_owner_state ON sources(owner_id,active,id);
CREATE INDEX source_creator_lookup ON source_creators(owner_id,creator_id,valid_to);
CREATE INDEX source_group_lookup ON source_groups(owner_id,group_id,valid_to);
CREATE INDEX permission_source ON permission_evidence(owner_id,source_id,kind,checked_at);
CREATE INDEX audit_owner_time ON audit_logs(owner_id,created_at);
