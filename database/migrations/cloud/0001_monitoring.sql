-- PREPARED ONLY. Actual PostgreSQL migration/RLS/concurrency/restore: NOT RUN.
-- Apply only after separate resource/deployment approval to a Supabase project.
-- Runtime uses ordinary authenticated owner/monitor subjects, never privileged keys.
BEGIN;
CREATE SCHEMA clipintel_private;
REVOKE ALL ON SCHEMA clipintel_private FROM PUBLIC, anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA clipintel_private REVOKE ALL ON TABLES FROM PUBLIC, anon, authenticated;
ALTER DEFAULT PRIVILEGES IN SCHEMA clipintel_private REVOKE ALL ON FUNCTIONS FROM PUBLIC, anon, authenticated;

CREATE TABLE clipintel_private.owners (
 owner_id uuid PRIMARY KEY, config_epoch bigint NOT NULL DEFAULT 0 CHECK(config_epoch>=0),
 snapshot_digest text NOT NULL DEFAULT '', collection_enabled boolean NOT NULL DEFAULT false,
 stream_epoch uuid NOT NULL DEFAULT gen_random_uuid()
);
-- Provision/revoke this mapping as the operator only. There is no enrollment RPC.
CREATE TABLE clipintel_private.subject_bindings (
 subject_id uuid PRIMARY KEY, owner_id uuid NOT NULL REFERENCES clipintel_private.owners(owner_id),
 capability text NOT NULL CHECK(capability IN ('owner','monitor')), active boolean NOT NULL DEFAULT false
);
CREATE TABLE clipintel_private.config_staging (
 owner_id uuid NOT NULL REFERENCES clipintel_private.owners(owner_id), snapshot_id uuid NOT NULL,
 epoch bigint NOT NULL CHECK(epoch>=0), chunk_index integer NOT NULL CHECK(chunk_index>=0),
 total integer NOT NULL CHECK(total>0), digest text NOT NULL CHECK(digest ~ '^[0-9a-f]{64}$'),
 records jsonb NOT NULL CHECK(jsonb_typeof(records)='array'),
 expires_at timestamptz NOT NULL DEFAULT clock_timestamp()+interval '1 hour',
 PRIMARY KEY(owner_id,snapshot_id,chunk_index), CHECK(chunk_index<total),CHECK(octet_length(records::text)<=65536)
);
CREATE TABLE clipintel_private.config_records (
 owner_id uuid NOT NULL REFERENCES clipintel_private.owners(owner_id), kind text NOT NULL, record_key text NOT NULL,
 data jsonb NOT NULL CHECK(jsonb_typeof(data)='object'), config_epoch bigint NOT NULL,
 PRIMARY KEY(owner_id,kind,record_key)
);
CREATE TABLE clipintel_private.accounts (
 owner_id uuid NOT NULL REFERENCES clipintel_private.owners(owner_id), account_id uuid NOT NULL,
 namespace text NOT NULL CHECK(namespace ~ '^[a-z][a-z0-9_-]{0,63}$'), provider_account_id text NOT NULL CHECK(length(provider_account_id) BETWEEN 1 AND 256),
 config_generation text NOT NULL CHECK(config_generation ~ '^[0-9a-f]{64}$'), policy_generation text NOT NULL CHECK(length(policy_generation) BETWEEN 1 AND 120),
 policy_expires_at timestamptz NOT NULL, observed_at timestamptz NOT NULL, expires_at timestamptz NOT NULL,
 provenance text NOT NULL CHECK(provenance IN('fixture','provider')), enabled boolean NOT NULL DEFAULT false,
 interval_seconds integer NOT NULL DEFAULT 900 CHECK(interval_seconds BETWEEN 60 AND 604800),
 project_reference text NOT NULL DEFAULT '', uploads_playlist_id text, metrics_permitted boolean NOT NULL DEFAULT false,
 ranking_permitted boolean NOT NULL DEFAULT false, provider_cursor text CHECK(length(provider_cursor)<=4096),
 window_start timestamptz,window_end timestamptz, next_due timestamptz NOT NULL DEFAULT clock_timestamp(),
 last_attempt timestamptz,last_success timestamptz,error_code text,
 work_id uuid NOT NULL DEFAULT gen_random_uuid(),lease_id uuid,lease_until timestamptz,fence bigint NOT NULL DEFAULT 0,
 attempts integer NOT NULL DEFAULT 0 CHECK(attempts BETWEEN 0 AND 5),provider_sent boolean NOT NULL DEFAULT false,
 state text NOT NULL DEFAULT 'pending' CHECK(state IN('pending','running','failed','blocked')),
 PRIMARY KEY(owner_id,account_id),UNIQUE(owner_id,namespace,provider_account_id),
 CHECK(expires_at>observed_at),CHECK(NOT ranking_permitted OR namespace<>'youtube')
);
CREATE TABLE clipintel_private.authorities (
 owner_id uuid NOT NULL,account_id uuid NOT NULL,authority text NOT NULL DEFAULT 'local' CHECK(authority IN('local','quiescing','cloud')),
 generation bigint NOT NULL DEFAULT 0 CHECK(generation>=0),operation_id text,target text CHECK(target IN('local','cloud')),
 drain_until timestamptz,grant_until timestamptz,
 PRIMARY KEY(owner_id,account_id),FOREIGN KEY (owner_id,account_id) REFERENCES clipintel_private.accounts(owner_id,account_id)
);
CREATE TABLE clipintel_private.discovery_windows (
 owner_id uuid NOT NULL,window_id uuid NOT NULL DEFAULT gen_random_uuid(),account_id uuid NOT NULL,parent_id uuid,
 started_at timestamptz NOT NULL,ended_at timestamptz NOT NULL,
 state text NOT NULL DEFAULT 'pending' CHECK(state IN('pending','partial','complete','split','coverage_gap')),
 provider_cursor text CHECK(length(provider_cursor)<=2048),seen_cursors jsonb NOT NULL DEFAULT '[]' CHECK(jsonb_typeof(seen_cursors)='array'),
 page_count integer NOT NULL DEFAULT 0 CHECK(page_count>=0),item_count integer NOT NULL DEFAULT 0 CHECK(item_count>=0),
 reset_count integer NOT NULL DEFAULT 0 CHECK(reset_count BETWEEN 0 AND 1),
 observed_at timestamptz NOT NULL,expires_at timestamptz NOT NULL,
 PRIMARY KEY(owner_id,window_id),FOREIGN KEY (owner_id,account_id) REFERENCES clipintel_private.accounts(owner_id,account_id),
 FOREIGN KEY (owner_id,parent_id) REFERENCES clipintel_private.discovery_windows(owner_id,window_id),
 CHECK(started_at<ended_at),CHECK(started_at=date_trunc('minute',started_at) AND ended_at=date_trunc('minute',ended_at)),
 UNIQUE(owner_id,account_id,parent_id,started_at,ended_at)
);
ALTER TABLE clipintel_private.accounts ADD COLUMN current_window_id uuid;
ALTER TABLE clipintel_private.accounts ADD FOREIGN KEY (owner_id,current_window_id) REFERENCES clipintel_private.discovery_windows(owner_id,window_id);
CREATE TABLE clipintel_private.quota_bindings (
 owner_id uuid NOT NULL REFERENCES clipintel_private.owners(owner_id),project_reference text NOT NULL CHECK(project_reference ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$'),
 mode text NOT NULL DEFAULT 'quiescing' CHECK(mode IN('local','quiescing','cloud')),generation bigint NOT NULL DEFAULT 0,
 quota_day date NOT NULL,spent_watermark integer NOT NULL DEFAULT 8000 CHECK(spent_watermark>=0),
 limit_units integer NOT NULL DEFAULT 8000 CHECK(limit_units BETWEEN 1 AND 8000),
 rate_remaining integer CHECK(rate_remaining>=0),rate_reset timestamptz,
 PRIMARY KEY(owner_id,project_reference)
);
CREATE TABLE clipintel_private.quota_days (
 owner_id uuid NOT NULL,project_reference text NOT NULL,quota_day date NOT NULL,
 reserved_units integer NOT NULL DEFAULT 0 CHECK(reserved_units>=0),attempted_units integer NOT NULL DEFAULT 0 CHECK(attempted_units>=0),
 PRIMARY KEY(owner_id,project_reference,quota_day),
 FOREIGN KEY (owner_id,project_reference) REFERENCES clipintel_private.quota_bindings(owner_id,project_reference)
);
CREATE TABLE clipintel_private.quota_reservations (
 owner_id uuid NOT NULL,reservation_id uuid NOT NULL DEFAULT gen_random_uuid(),project_reference text NOT NULL,quota_day date NOT NULL,
 operation_id text NOT NULL,endpoint text NOT NULL CHECK(endpoint IN('channels','playlistItems','videos','clips','users','auth')),
 units integer NOT NULL DEFAULT 1 CHECK(units=1),generation bigint NOT NULL,lease_id uuid,work_id uuid,
 state text NOT NULL DEFAULT 'reserved' CHECK(state IN('reserved','attempted','finished','released')),
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(),attempted_at timestamptz,
 PRIMARY KEY(owner_id,reservation_id),UNIQUE(owner_id,operation_id),
 FOREIGN KEY (owner_id,project_reference,quota_day) REFERENCES clipintel_private.quota_days(owner_id,project_reference,quota_day)
);
CREATE TABLE clipintel_private.operations (
 owner_id uuid NOT NULL REFERENCES clipintel_private.owners(owner_id),operation_id text NOT NULL CHECK(length(operation_id) BETWEEN 1 AND 200),
 kind text NOT NULL,request_digest text NOT NULL,result jsonb,expires_at timestamptz NOT NULL,
 PRIMARY KEY(owner_id,operation_id)
);
CREATE TABLE clipintel_private.scopes (
 owner_id uuid NOT NULL,scope_id uuid NOT NULL DEFAULT gen_random_uuid(),account_id uuid NOT NULL,
 namespace text NOT NULL,policy_generation text NOT NULL,stream_epoch uuid NOT NULL DEFAULT gen_random_uuid(),
 event_floor bigint NOT NULL DEFAULT 0,upper_watermark bigint NOT NULL DEFAULT 0,
 observed_at timestamptz NOT NULL,expires_at timestamptz NOT NULL,provenance text NOT NULL CHECK(provenance IN('fixture','provider')),
 PRIMARY KEY(owner_id,scope_id),UNIQUE(owner_id,account_id,namespace,policy_generation),
 FOREIGN KEY (owner_id,account_id) REFERENCES clipintel_private.accounts(owner_id,account_id)
);
CREATE TABLE clipintel_private.content_items (
 owner_id uuid NOT NULL,content_id uuid NOT NULL DEFAULT gen_random_uuid(),account_id uuid NOT NULL,
 namespace text NOT NULL,provider_content_id text NOT NULL,metadata jsonb NOT NULL,
 discovered_at timestamptz NOT NULL,observed_at timestamptz NOT NULL,expires_at timestamptz NOT NULL,
 provenance text NOT NULL CHECK(provenance IN('fixture','provider')),
 PRIMARY KEY(owner_id,content_id),UNIQUE (owner_id, namespace, provider_content_id),
 FOREIGN KEY (owner_id,account_id) REFERENCES clipintel_private.accounts(owner_id,account_id)
);
CREATE TABLE clipintel_private.sync_events (
 owner_id uuid NOT NULL,scope_id uuid NOT NULL,event_id uuid NOT NULL DEFAULT gen_random_uuid(),
 sequence bigint GENERATED ALWAYS AS IDENTITY,event jsonb NOT NULL CHECK(octet_length(event::text)<=16384),
 observed_at timestamptz NOT NULL,expires_at timestamptz NOT NULL,
 PRIMARY KEY(owner_id,scope_id,sequence),UNIQUE(owner_id,event_id),
 FOREIGN KEY (owner_id,scope_id) REFERENCES clipintel_private.scopes(owner_id,scope_id)
);
CREATE TABLE clipintel_private.sync_receipts (
 owner_id uuid NOT NULL,scope_id uuid NOT NULL,stream_epoch uuid NOT NULL,cursor bigint NOT NULL CHECK(cursor>=0),
 digest text NOT NULL,observed_at timestamptz NOT NULL,expires_at timestamptz NOT NULL,
 PRIMARY KEY(owner_id,scope_id),FOREIGN KEY (owner_id,scope_id) REFERENCES clipintel_private.scopes(owner_id,scope_id)
);
-- Operator measurements only. Unknown/stale usage fails closed, never guesses free capacity.
CREATE TABLE clipintel_private.usage (
 owner_id uuid PRIMARY KEY REFERENCES clipintel_private.owners(owner_id),observed_at timestamptz NOT NULL,
 database_bytes bigint NOT NULL CHECK(database_bytes>=0),database_limit_bytes bigint NOT NULL CHECK(database_limit_bytes BETWEEN 1 AND 400000000),
 egress_bytes bigint NOT NULL CHECK(egress_bytes>=0),egress_limit_bytes bigint NOT NULL CHECK(egress_limit_bytes BETWEEN 1 AND 4000000000),
 remaining_requests integer NOT NULL DEFAULT 20 CHECK(remaining_requests BETWEEN 0 AND 20)
);
CREATE INDEX accounts_due ON clipintel_private.accounts(owner_id,next_due,last_attempt) WHERE enabled;
CREATE INDEX events_scope_sequence ON clipintel_private.sync_events(owner_id,scope_id,sequence);
CREATE INDEX events_expiry ON clipintel_private.sync_events(owner_id,expires_at);
CREATE INDEX staging_expiry ON clipintel_private.config_staging(owner_id,expires_at);
CREATE INDEX operations_expiry ON clipintel_private.operations(owner_id,expires_at);
CREATE INDEX windows_pending ON clipintel_private.discovery_windows(owner_id,account_id,started_at) WHERE state IN('pending','partial');

CREATE FUNCTION clipintel_private.require_subject(capabilities text[]) RETURNS uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $helper$
DECLARE selected uuid;claims jsonb;
BEGIN
 claims:=coalesce(nullif(current_setting('request.jwt.claims',true),''),'{}')::jsonb;
 IF auth.uid() IS NULL OR coalesce(claims->>'role','')<>'authenticated' OR coalesce(claims->>'sub','')<>auth.uid()::text
 OR coalesce((claims->>'exp')::numeric,0)<=extract(epoch FROM clock_timestamp()) THEN
  RAISE EXCEPTION 'Authentication unavailable' USING ERRCODE='42501';
 END IF;
 SELECT b.owner_id INTO selected FROM clipintel_private.subject_bindings b
 WHERE b.subject_id=auth.uid() AND b.active AND b.capability=ANY(capabilities);
 IF selected IS NULL THEN RAISE EXCEPTION 'Capability unavailable' USING ERRCODE='42501'; END IF;
 RETURN selected;
END $helper$;

CREATE FUNCTION clipintel_private.require_keys(value jsonb,allowed text[],required text[] DEFAULT ARRAY[]::text[]) RETURNS void
LANGUAGE plpgsql SET search_path = '' AS $helper$
BEGIN
 IF jsonb_typeof(value) IS DISTINCT FROM 'object' OR octet_length(value::text)>262144
 OR EXISTS(SELECT 1 FROM jsonb_object_keys(value) k WHERE NOT k=ANY(allowed))
 OR EXISTS(SELECT 1 FROM unnest(required) k WHERE NOT value ? k) THEN
  RAISE EXCEPTION 'Invalid request' USING ERRCODE='22023';
 END IF;
END $helper$;

CREATE FUNCTION clipintel_private.canonical(value jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE SET search_path = '' AS $helper$
DECLARE result text;
BEGIN
 CASE jsonb_typeof(value)
 WHEN 'object' THEN SELECT '{'||coalesce(string_agg(to_jsonb(key)::text||':'||clipintel_private.canonical(v),',' ORDER BY key COLLATE "C"),'')||'}'
 INTO result FROM jsonb_each(value) e(key,v);
 WHEN 'array' THEN SELECT '['||coalesce(string_agg(clipintel_private.canonical(v),',' ORDER BY ord),'')||']'
 INTO result FROM jsonb_array_elements(value) WITH ORDINALITY e(v,ord);
 ELSE result:=value::text;
 END CASE;
 RETURN result;
END $helper$;

CREATE FUNCTION clipintel_private.request_hash(value jsonb) RETURNS text
LANGUAGE sql IMMUTABLE SET search_path = '' AS $helper$
 SELECT encode(sha256(convert_to(clipintel_private.canonical(value),'UTF8')),'hex')
$helper$;

CREATE FUNCTION clipintel_private.begin_operation(selected uuid,id text,operation_kind text,payload jsonb,expiry timestamptz) RETURNS jsonb
LANGUAGE plpgsql SET search_path = '' AS $helper$
DECLARE previous clipintel_private.operations%ROWTYPE;
BEGIN
 IF length(id) NOT BETWEEN 1 AND 200 THEN RAISE EXCEPTION 'Invalid operation'; END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended(selected::text||':'||id,0));
 SELECT * INTO previous FROM clipintel_private.operations WHERE owner_id=selected AND operation_id=id FOR UPDATE;
 IF FOUND THEN
  IF previous.kind<>operation_kind OR previous.request_digest<>clipintel_private.request_hash(payload) OR previous.expires_at<=clock_timestamp() THEN
   RAISE EXCEPTION 'Operation conflict' USING ERRCODE='40001';
  END IF;
  RETURN previous.result;
 END IF;
 INSERT INTO clipintel_private.operations VALUES(selected,id,operation_kind,clipintel_private.request_hash(payload),NULL,expiry);
 RETURN NULL;
END $helper$;

CREATE FUNCTION clipintel_private.require_config_record(value jsonb) RETURNS void
LANGUAGE plpgsql SET search_path = '' AS $helper$
DECLARE kind text;data jsonb;allowed text[];
BEGIN
 PERFORM clipintel_private.require_keys(value,ARRAY['kind','data'],ARRAY['kind','data']);
 kind:=value->>'kind';data:=value->'data';
 CASE kind
 WHEN 'groups' THEN allowed:=ARRAY['id','revision','display_name','storage_label','active','deactivated_at'];
 WHEN 'creators' THEN allowed:=ARRAY['id','revision','display_name','storage_label','active','deactivated_at','priority','language','monitoring_interval','primary_storage_group_id','group_ids'];
 WHEN 'platforms' THEN allowed:=ARRAY['id','revision','display_name','adapter_key','active','deactivated_at'];
 WHEN 'sources' THEN allowed:=ARRAY['id','revision','platform_id','label','url','canonical_id','content_type','ownership','priority','monitoring_interval','active','deactivated_at','creator_ids','group_ids','effective_enabled','associations','permissions'];
 WHEN 'discovery_settings' THEN allowed:=ARRAY['revision','paused','backfill_hours','overlap_minutes'];
 WHEN 'monitor_accounts' THEN allowed:=ARRAY['account_id','namespace','provider_account_id','config_generation','policy_generation','policy_expires_at','observed_at','expires_at','provenance','enabled','interval_seconds','checkpoint','project_reference','metrics_permitted','ranking_permitted','binding_ids','source_ids'];
 ELSE RAISE EXCEPTION 'Unsupported configuration record';
 END CASE;
 PERFORM clipintel_private.require_keys(data,allowed);
 IF kind='monitor_accounts' THEN
  PERFORM clipintel_private.require_keys(data,allowed,ARRAY['account_id','namespace','provider_account_id','config_generation','policy_generation','policy_expires_at','observed_at','expires_at','provenance','enabled','interval_seconds','checkpoint','binding_ids','source_ids']);
  PERFORM (data->>'account_id')::uuid;
  PERFORM clipintel_private.require_keys(data->'checkpoint',ARRAY['cursor','uploads_playlist_id','window_start','window_end']);
  IF jsonb_typeof(data->'binding_ids')<>'array' OR jsonb_typeof(data->'source_ids')<>'array' THEN RAISE EXCEPTION 'Invalid binding references';END IF;
  PERFORM value::text::uuid FROM jsonb_array_elements_text(data->'binding_ids');
  PERFORM value::text::uuid FROM jsonb_array_elements_text(data->'source_ids');
  IF data->>'namespace'='twitch' AND data->>'project_reference'<>'twitch-client' THEN RAISE EXCEPTION 'Shared Twitch client reference required';END IF;
  IF octet_length((data->'checkpoint')::text)>8192 OR (data->>'expires_at')::timestamptz<=(data->>'observed_at')::timestamptz THEN RAISE EXCEPTION 'Invalid account clocks';END IF;
  IF (data->>'expires_at')::timestamptz<=clock_timestamp() OR (data->>'policy_expires_at')::timestamptz<=clock_timestamp() THEN RAISE EXCEPTION 'Snapshot policy expired';END IF;
 ELSIF kind<>'discovery_settings' THEN
  PERFORM (data->>'id')::uuid;
  IF NOT data ? 'revision' OR (data->>'revision')::bigint<1 THEN RAISE EXCEPTION 'Missing configuration revision';END IF;
 END IF;
 IF data ? 'associations' THEN
  IF jsonb_typeof(data->'associations')<>'array' THEN RAISE EXCEPTION 'Invalid associations'; END IF;
  PERFORM clipintel_private.require_keys(a,ARRAY['kind','target_id','active','revision'],ARRAY['kind','target_id','active','revision']) FROM jsonb_array_elements(data->'associations') a;
 END IF;
 IF data ? 'permissions' THEN
  PERFORM clipintel_private.require_keys(data->'permissions',ARRAY['acquisition','usage'],ARRAY['acquisition','usage']);
  IF data->'permissions'->>'acquisition' NOT IN('UNKNOWN','VERIFIED','DENIED') OR data->'permissions'->>'usage' NOT IN('UNKNOWN','VERIFIED','DENIED') THEN RAISE EXCEPTION 'Invalid permissions';END IF;
 END IF;
END $helper$;

CREATE FUNCTION clipintel_private.require_lease(selected uuid,request jsonb) RETURNS clipintel_private.accounts
LANGUAGE plpgsql SET search_path = '' AS $helper$
DECLARE a clipintel_private.accounts%ROWTYPE;authority clipintel_private.authorities%ROWTYPE;
BEGIN
 SELECT * INTO a FROM clipintel_private.accounts WHERE owner_id=selected AND lease_id=(request->>'lease_id')::uuid FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Lease unavailable' USING ERRCODE='40001';END IF;
 SELECT * INTO authority FROM clipintel_private.authorities WHERE owner_id=selected AND account_id=a.account_id FOR UPDATE;
 IF a.state<>'running' OR a.lease_until<=clock_timestamp() OR a.fence<>(request->>'fence')::bigint
 OR NOT a.enabled OR a.policy_expires_at<=clock_timestamp() OR a.expires_at<=clock_timestamp()
 OR authority.authority<>'cloud' OR authority.generation<>(request->>'authority_generation')::bigint
 OR a.config_generation<>request->>'config_generation'
 OR NOT EXISTS(SELECT 1 FROM clipintel_private.owners o WHERE o.owner_id=selected AND o.collection_enabled) THEN
  RAISE EXCEPTION 'Stale lease or policy' USING ERRCODE='40001';
 END IF;
 RETURN a;
END $helper$;

CREATE FUNCTION clipintel_private.reserve_capacity(selected uuid,reservation_bytes bigint) RETURNS void
LANGUAGE plpgsql SET search_path = '' AS $helper$
DECLARE usage_row clipintel_private.usage%ROWTYPE;measured bigint;
BEGIN
 IF reservation_bytes<0 OR reservation_bytes>4194304 THEN RAISE EXCEPTION 'Invalid capacity reservation';END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('clipintel:global-capacity',0));
 SELECT * INTO usage_row FROM clipintel_private.usage WHERE owner_id=selected FOR UPDATE;
 IF NOT FOUND OR usage_row.observed_at<clock_timestamp()-interval '1 hour' OR usage_row.observed_at>clock_timestamp()+interval '30 seconds' THEN RAISE EXCEPTION 'Measured capacity unavailable';END IF;
 measured:=greatest(pg_database_size(current_database()),usage_row.database_bytes);
 IF measured>=usage_row.database_limit_bytes*0.9 OR measured+reservation_bytes>usage_row.database_limit_bytes*0.9 OR usage_row.egress_bytes>=usage_row.egress_limit_bytes*0.9 THEN RAISE EXCEPTION 'Cloud capacity exhausted' USING ERRCODE='54000';END IF;
 UPDATE clipintel_private.usage SET database_bytes=measured+reservation_bytes WHERE owner_id=selected;
END $helper$;

CREATE FUNCTION clipintel_private.reply(selected uuid,value jsonb) RETURNS jsonb
LANGUAGE plpgsql SET search_path = '' AS $helper$
DECLARE size_bytes bigint;limit_bytes bigint;spent bigint;
BEGIN
 size_bytes:=octet_length(value::text);
 IF size_bytes>262144 THEN RAISE EXCEPTION 'Response byte limit';END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended('clipintel:global-capacity',0));
 SELECT egress_limit_bytes INTO limit_bytes FROM clipintel_private.usage WHERE owner_id=selected FOR UPDATE;
 IF FOUND THEN
  SELECT coalesce(sum(egress_bytes),0) INTO spent FROM clipintel_private.usage;
  IF spent+size_bytes>least(limit_bytes,4000000000) THEN RAISE EXCEPTION 'Cloud egress exhausted' USING ERRCODE='54000';END IF;
  UPDATE clipintel_private.usage SET egress_bytes=egress_bytes+size_bytes WHERE owner_id=selected;
 END IF;
 RETURN value;
END $helper$;

CREATE FUNCTION public.stage_config(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;item jsonb;previous clipintel_private.config_staging%ROWTYPE;next_index integer;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner']);
 PERFORM clipintel_private.require_keys(request,ARRAY['snapshot_id','epoch','index','total','digest','records'],ARRAY['snapshot_id','epoch','index','total','digest','records']);
 IF octet_length(request::text)>65536 OR jsonb_typeof(request->'records')<>'array' OR jsonb_array_length(request->'records')>50 THEN RAISE EXCEPTION 'Configuration chunk limit';END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(request->'records') LOOP PERFORM clipintel_private.require_config_record(item);END LOOP;
 PERFORM clipintel_private.reserve_capacity(selected,octet_length(request::text)*4+8192);
 PERFORM pg_advisory_xact_lock(hashtextextended(selected::text||':'||(request->>'snapshot_id'),0));
 SELECT * INTO previous FROM clipintel_private.config_staging WHERE owner_id=selected AND snapshot_id=(request->>'snapshot_id')::uuid AND chunk_index=(request->>'index')::integer;
 IF FOUND AND (previous.epoch<>(request->>'epoch')::bigint OR previous.total<>(request->>'total')::integer OR previous.digest<>request->>'digest' OR previous.records<>request->'records') THEN RAISE EXCEPTION 'Mutated configuration chunk' USING ERRCODE='40001';END IF;
 INSERT INTO clipintel_private.config_staging(owner_id,snapshot_id,epoch,chunk_index,total,digest,records)
 VALUES(selected,(request->>'snapshot_id')::uuid,(request->>'epoch')::bigint,(request->>'index')::integer,(request->>'total')::integer,request->>'digest',request->'records') ON CONFLICT(owner_id,snapshot_id,chunk_index) DO UPDATE SET expires_at=clock_timestamp()+interval '1 hour';
 SELECT coalesce(min(missing.chunk_index),(request->>'total')::integer) INTO next_index FROM generate_series(0,least((request->>'total')::integer-1,(SELECT count(*)::integer FROM clipintel_private.config_staging WHERE owner_id=selected AND snapshot_id=(request->>'snapshot_id')::uuid))) missing(chunk_index)
 WHERE NOT EXISTS(SELECT 1 FROM clipintel_private.config_staging staged WHERE staged.owner_id=selected AND staged.snapshot_id=(request->>'snapshot_id')::uuid AND staged.chunk_index=missing.chunk_index AND staged.total=(request->>'total')::integer AND staged.epoch=(request->>'epoch')::bigint AND staged.digest=request->>'digest' AND staged.expires_at>clock_timestamp());
 RETURN clipintel_private.reply(selected,jsonb_build_object('accepted',true,'index',(request->>'index')::integer,'next_index',next_index));
END $rpc$;

CREATE FUNCTION public.commit_config(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;o clipintel_private.owners%ROWTYPE;stage clipintel_private.config_staging%ROWTYPE;records jsonb;item jsonb;data jsonb;paused boolean;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner']);
 PERFORM clipintel_private.require_keys(request,ARRAY['snapshot_id','expected_epoch'],ARRAY['snapshot_id','expected_epoch']);
 SELECT * INTO o FROM clipintel_private.owners WHERE owner_id=selected FOR UPDATE;
 SELECT * INTO stage FROM clipintel_private.config_staging WHERE owner_id=selected AND snapshot_id=(request->>'snapshot_id')::uuid ORDER BY chunk_index LIMIT 1;
 IF NOT FOUND THEN RAISE EXCEPTION 'Snapshot unavailable'; END IF;
 IF o.config_epoch=stage.epoch AND o.snapshot_digest=stage.digest THEN RETURN clipintel_private.reply(selected,jsonb_build_object('accepted',true,'epoch',o.config_epoch));END IF;
 IF o.config_epoch<>(request->>'expected_epoch')::bigint OR stage.epoch<=o.config_epoch OR stage.expires_at<=clock_timestamp()
 OR (SELECT count(*) FROM clipintel_private.config_staging WHERE owner_id=selected AND snapshot_id=stage.snapshot_id AND epoch=stage.epoch AND total=stage.total AND digest=stage.digest AND expires_at>clock_timestamp())<>stage.total THEN RAISE EXCEPTION 'Incomplete or stale snapshot' USING ERRCODE='40001';END IF;
 SELECT jsonb_agg(record ORDER BY c.chunk_index,r.ord) INTO records FROM clipintel_private.config_staging c CROSS JOIN LATERAL jsonb_array_elements(c.records) WITH ORDINALITY r(record,ord) WHERE c.owner_id=selected AND c.snapshot_id=stage.snapshot_id;
 records:=coalesce(records,'[]');
 IF clipintel_private.request_hash(records)<>stage.digest THEN RAISE EXCEPTION 'Snapshot digest mismatch' USING ERRCODE='40001';END IF;
 PERFORM clipintel_private.reserve_capacity(selected,least(4194304,octet_length(records::text)*4+32768));
 -- Atomic replacement touches only the minimal configuration mirror, never local decisions.
 DELETE FROM clipintel_private.config_records WHERE owner_id=selected;
 FOR item IN SELECT value FROM jsonb_array_elements(records) LOOP
  PERFORM clipintel_private.require_config_record(item);data:=item->'data';
  INSERT INTO clipintel_private.config_records VALUES(selected,item->>'kind',coalesce(data->>'id',data->>'account_id','settings'),data,stage.epoch);
 END LOOP;
 SELECT coalesce((c.data->>'paused')::boolean,true) INTO paused FROM clipintel_private.config_records c WHERE c.owner_id=selected AND c.kind='discovery_settings';
 paused:=coalesce(paused,true);
 UPDATE clipintel_private.accounts SET enabled=false,fence=fence+1,lease_until=NULL,state='pending' WHERE owner_id=selected;
 FOR data IN SELECT c.data FROM clipintel_private.config_records c WHERE c.owner_id=selected AND c.kind='monitor_accounts' LOOP
  IF data->>'namespace'='twitch' AND coalesce(data->>'project_reference','')<>'twitch-client' THEN RAISE EXCEPTION 'Shared Twitch client reference required';END IF;
  INSERT INTO clipintel_private.accounts(owner_id,account_id,namespace,provider_account_id,config_generation,policy_generation,policy_expires_at,observed_at,expires_at,provenance,enabled,interval_seconds,project_reference,uploads_playlist_id,metrics_permitted,ranking_permitted,provider_cursor,window_start,window_end)
  VALUES(selected,(data->>'account_id')::uuid,data->>'namespace',data->>'provider_account_id',data->>'config_generation',data->>'policy_generation',(data->>'policy_expires_at')::timestamptz,(data->>'observed_at')::timestamptz,(data->>'expires_at')::timestamptz,data->>'provenance',NOT paused AND (data->>'enabled')::boolean,(data->>'interval_seconds')::integer,coalesce(data->>'project_reference',''),data->'checkpoint'->>'uploads_playlist_id',coalesce((data->>'metrics_permitted')::boolean,false),coalesce((data->>'ranking_permitted')::boolean,false),data->'checkpoint'->>'cursor',(data->'checkpoint'->>'window_start')::timestamptz,(data->'checkpoint'->>'window_end')::timestamptz)
  ON CONFLICT(owner_id,account_id) DO UPDATE SET config_generation=excluded.config_generation,policy_generation=excluded.policy_generation,policy_expires_at=excluded.policy_expires_at,observed_at=excluded.observed_at,expires_at=excluded.expires_at,enabled=excluded.enabled,interval_seconds=excluded.interval_seconds,project_reference=excluded.project_reference,uploads_playlist_id=excluded.uploads_playlist_id,metrics_permitted=excluded.metrics_permitted,ranking_permitted=excluded.ranking_permitted;
  IF EXISTS(SELECT 1 FROM clipintel_private.accounts a WHERE a.owner_id=selected AND a.account_id=(data->>'account_id')::uuid AND (a.namespace<>data->>'namespace' OR a.provider_account_id<>data->>'provider_account_id' OR a.provenance<>data->>'provenance')) THEN RAISE EXCEPTION 'Account identity changed';END IF;
  INSERT INTO clipintel_private.authorities(owner_id,account_id) VALUES(selected,(data->>'account_id')::uuid) ON CONFLICT DO NOTHING;
  INSERT INTO clipintel_private.scopes(owner_id,account_id,namespace,policy_generation,observed_at,expires_at,provenance) VALUES(selected,(data->>'account_id')::uuid,data->>'namespace',data->>'policy_generation',(data->>'observed_at')::timestamptz,(data->>'expires_at')::timestamptz,data->>'provenance') ON CONFLICT(owner_id,account_id,namespace,policy_generation) DO UPDATE SET expires_at=excluded.expires_at;
 END LOOP;
 UPDATE clipintel_private.owners SET config_epoch=stage.epoch,snapshot_digest=stage.digest WHERE owner_id=selected;
 RETURN clipintel_private.reply(selected,jsonb_build_object('accepted',true,'epoch',stage.epoch,'digest',stage.digest));
END $rpc$;

CREATE FUNCTION public.transfer_authority(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;a clipintel_private.authorities%ROWTYPE;result jsonb;wait_until timestamptz;handoff_now timestamptz:=clock_timestamp();
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner']);
 PERFORM clipintel_private.require_keys(request,ARRAY['account_id','target','expected_generation','operation_id','drain_until'],ARRAY['account_id','target','expected_generation','operation_id','drain_until']);
 IF request->>'target' NOT IN('local','cloud') OR (request->>'drain_until')::timestamptz>handoff_now+interval '5 minutes' THEN RAISE EXCEPTION 'Invalid handoff';END IF;
 result:=clipintel_private.begin_operation(selected,request->>'operation_id','authority',request,handoff_now+interval '24 hours');
 IF result IS NOT NULL AND result->>'authority'<>'quiescing' THEN RETURN clipintel_private.reply(selected,result);END IF;
 SELECT * INTO a FROM clipintel_private.authorities WHERE owner_id=selected AND account_id=(request->>'account_id')::uuid FOR UPDATE;
 IF NOT FOUND OR (a.authority<>'quiescing' AND a.generation<>(request->>'expected_generation')::bigint) OR (a.authority='quiescing' AND a.operation_id<>request->>'operation_id') THEN RAISE EXCEPTION 'Authority conflict' USING ERRCODE='40001';END IF;
 IF a.authority<>'quiescing' THEN
  SELECT greatest(handoff_now+interval '30 seconds',(request->>'drain_until')::timestamptz,coalesce(max(lease_until)+interval '30 seconds',handoff_now)) INTO wait_until FROM clipintel_private.accounts WHERE owner_id=selected AND account_id=a.account_id;
  UPDATE clipintel_private.authorities SET authority='quiescing',target=request->>'target',operation_id=request->>'operation_id',drain_until=wait_until,generation=generation+1,grant_until=NULL WHERE owner_id=selected AND account_id=a.account_id RETURNING * INTO a;
  UPDATE clipintel_private.accounts SET fence=fence+1,lease_until=NULL,state='pending' WHERE owner_id=selected AND account_id=a.account_id;
 ELSIF a.drain_until<=handoff_now THEN
  UPDATE clipintel_private.authorities SET authority=target,grant_until=handoff_now+interval '120 seconds' WHERE owner_id=selected AND account_id=a.account_id RETURNING * INTO a;
 END IF;
 result:=jsonb_build_object('owner_id',selected,'account_id',a.account_id,'authority',a.authority,'generation',a.generation,'server_time',handoff_now,'grant_until',coalesce(a.grant_until,a.drain_until+interval '120 seconds'));
 UPDATE clipintel_private.operations op SET result=transfer_authority.result WHERE op.owner_id=selected AND op.operation_id=request->>'operation_id';
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.transfer_quota(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;q clipintel_private.quota_bindings%ROWTYPE;result jsonb;day date:=(clock_timestamp() AT TIME ZONE 'America/Los_Angeles')::date;baseline integer;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner']);
 PERFORM clipintel_private.require_keys(request,ARRAY['project_reference','mode','expected_generation','operation_id','quota_day','spent_watermark','limit_units'],ARRAY['project_reference','mode','expected_generation','operation_id','quota_day','spent_watermark','limit_units']);
 IF request->>'mode' NOT IN('local','cloud') OR (request->>'quota_day')::date<>day OR (request->>'spent_watermark')::integer<0 OR (request->>'limit_units')::integer<1 THEN RAISE EXCEPTION 'Invalid quota transfer';END IF;
 result:=clipintel_private.begin_operation(selected,request->>'operation_id','quota-transfer',request,clock_timestamp()+interval '2 days');
 IF result IS NOT NULL THEN RETURN clipintel_private.reply(selected,result);END IF;
 PERFORM pg_advisory_xact_lock(hashtextextended(selected::text||':'||(request->>'project_reference'),1));
 SELECT * INTO q FROM clipintel_private.quota_bindings WHERE owner_id=selected AND project_reference=request->>'project_reference' FOR UPDATE;
 IF FOUND AND q.generation<>(request->>'expected_generation')::bigint OR NOT FOUND AND (request->>'expected_generation')::bigint<>0 THEN RAISE EXCEPTION 'Quota generation conflict' USING ERRCODE='40001';END IF;
 SELECT greatest((request->>'spent_watermark')::integer,coalesce(max(d.attempted_units+d.reserved_units),0),CASE WHEN q.quota_day=day THEN coalesce(q.spent_watermark,0) ELSE 0 END) INTO baseline FROM clipintel_private.quota_days d WHERE d.owner_id=selected AND d.project_reference=request->>'project_reference' AND d.quota_day=day;
 IF request->>'mode'='local' AND EXISTS(SELECT 1 FROM clipintel_private.accounts a JOIN clipintel_private.authorities x USING(owner_id,account_id) WHERE a.owner_id=selected AND a.project_reference=request->>'project_reference' AND x.authority<>'local') THEN RAISE EXCEPTION 'Project still enrolled';END IF;
 INSERT INTO clipintel_private.quota_bindings(owner_id,project_reference,mode,generation,quota_day,spent_watermark,limit_units) VALUES(selected,request->>'project_reference',request->>'mode',coalesce(q.generation,0)+1,day,baseline,least(8000,(request->>'limit_units')::integer))
 ON CONFLICT(owner_id,project_reference) DO UPDATE SET mode=excluded.mode,generation=excluded.generation,quota_day=excluded.quota_day,spent_watermark=excluded.spent_watermark,limit_units=least(clipintel_private.quota_bindings.limit_units,excluded.limit_units) RETURNING * INTO q;
 INSERT INTO clipintel_private.quota_days(owner_id,project_reference,quota_day,attempted_units) VALUES(selected,q.project_reference,day,baseline)
 ON CONFLICT(owner_id,project_reference,quota_day) DO UPDATE SET attempted_units=greatest(clipintel_private.quota_days.attempted_units,excluded.attempted_units-clipintel_private.quota_days.reserved_units);
 result:=jsonb_build_object('owner_id',selected,'project_reference',q.project_reference,'mode',q.mode,'generation',q.generation,'quota_day',day,'spent_watermark',baseline,'limit_units',q.limit_units,'server_time',clock_timestamp());
 UPDATE clipintel_private.operations op SET result=transfer_quota.result WHERE op.owner_id=selected AND op.operation_id=request->>'operation_id';
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.claim_due(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;a clipintel_private.accounts%ROWTYPE;x clipintel_private.authorities%ROWTYPE;s clipintel_private.scopes%ROWTYPE;u clipintel_private.usage%ROWTYPE;w clipintel_private.discovery_windows%ROWTYPE;leases jsonb:='[]';result jsonb;count_limit integer;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['monitor']);
 PERFORM clipintel_private.require_keys(request,ARRAY['invocation_id','limit','scan_mode'],ARRAY['invocation_id','limit']);
 PERFORM (request->>'invocation_id')::uuid;count_limit:=(request->>'limit')::integer;
 IF count_limit NOT BETWEEN 1 AND 4 OR coalesce(request->>'scan_mode','head') NOT IN('head','backfill') THEN RAISE EXCEPTION 'Invalid claim limit';END IF;
 result:=clipintel_private.begin_operation(selected,'claim:'||(request->>'invocation_id'),'claim',request,clock_timestamp()+interval '1 hour');
 IF result IS NOT NULL THEN RETURN clipintel_private.reply(selected,result);END IF;
 SELECT * INTO u FROM clipintel_private.usage WHERE owner_id=selected;
 IF NOT FOUND OR u.observed_at<clock_timestamp()-interval '1 hour' OR u.observed_at>clock_timestamp()+interval '30 seconds'
 OR u.database_bytes>=u.database_limit_bytes*0.9 OR u.egress_bytes>=u.egress_limit_bytes*0.9
 OR NOT EXISTS(SELECT 1 FROM clipintel_private.owners WHERE owner_id=selected AND collection_enabled)
 OR (coalesce(request->>'scan_mode','head')='backfill' AND (u.database_bytes>=u.database_limit_bytes*0.8 OR u.egress_bytes>=u.egress_limit_bytes*0.8)) THEN RETURN clipintel_private.reply(selected,jsonb_build_object('leases','[]'::jsonb,'budget',NULL));END IF;
 FOR a IN SELECT poll.* FROM clipintel_private.accounts poll JOIN clipintel_private.authorities auth_row USING(owner_id,account_id)
 WHERE poll.owner_id=selected AND poll.enabled AND poll.next_due<=clock_timestamp() AND poll.policy_expires_at>clock_timestamp()+interval '120 seconds' AND poll.expires_at>clock_timestamp()+interval '120 seconds'
 AND auth_row.authority='cloud' AND poll.attempts < 5 AND poll.state IN('pending','running') AND (poll.lease_until IS NULL OR poll.lease_until<=clock_timestamp())
 ORDER BY poll.next_due,coalesce(poll.last_attempt,'-infinity'::timestamptz),poll.account_id FOR UPDATE OF poll SKIP LOCKED LIMIT count_limit LOOP
  SELECT * INTO x FROM clipintel_private.authorities WHERE owner_id=selected AND account_id=a.account_id FOR UPDATE;
  UPDATE clipintel_private.accounts SET lease_id=gen_random_uuid(),lease_until=clock_timestamp()+interval '120 seconds',fence=fence+1,attempts=attempts+1,provider_sent=false,state='running',last_attempt=clock_timestamp() WHERE owner_id=selected AND account_id=a.account_id RETURNING * INTO a;
  IF a.namespace='twitch' THEN
   UPDATE clipintel_private.accounts SET window_start=coalesce(window_start,date_trunc('minute',clock_timestamp())-make_interval(hours=>coalesce((SELECT least(720,greatest(1,(data->>'backfill_hours')::integer)) FROM clipintel_private.config_records WHERE owner_id=selected AND kind='discovery_settings'),24))),window_end=coalesce(window_end,date_trunc('minute',clock_timestamp())) WHERE owner_id=selected AND account_id=a.account_id RETURNING * INTO a;
   SELECT * INTO w FROM clipintel_private.discovery_windows WHERE owner_id=selected AND account_id=a.account_id AND state IN('pending','partial') AND expires_at>clock_timestamp() ORDER BY started_at,window_id LIMIT 1 FOR UPDATE;
   IF NOT FOUND THEN
    INSERT INTO clipintel_private.discovery_windows(owner_id,account_id,started_at,ended_at,observed_at,expires_at) VALUES(selected,a.account_id,a.window_start,a.window_end,clock_timestamp(),least(a.expires_at,a.policy_expires_at)) RETURNING * INTO w;
   END IF;
   UPDATE clipintel_private.accounts SET current_window_id=w.window_id,provider_cursor=w.provider_cursor,window_start=w.started_at,window_end=w.ended_at WHERE owner_id=selected AND account_id=a.account_id RETURNING * INTO a;
  END IF;
  SELECT * INTO s FROM clipintel_private.scopes WHERE owner_id=selected AND account_id=a.account_id AND namespace=a.namespace AND policy_generation=a.policy_generation;
  IF NOT FOUND THEN RAISE EXCEPTION 'Scope unavailable';END IF;
  leases:=leases||jsonb_build_array(jsonb_build_object('lease_id',a.lease_id,'work_id',a.work_id,'account_id',a.account_id,'scope_id',s.scope_id,'namespace',a.namespace,'provider_account_id',a.provider_account_id,'project_reference',a.project_reference,'uploads_playlist_id',a.uploads_playlist_id,'authority_generation',x.generation,'config_generation',a.config_generation,'policy_generation',a.policy_generation,'policy_expires_at',a.policy_expires_at,'metrics_permitted',a.metrics_permitted,'ranking_permitted',a.ranking_permitted,'provenance',a.provenance,'fence',a.fence,'attempts',a.attempts,'expires_at',a.lease_until,'provider_cursor',a.provider_cursor,'window_start',a.window_start,'window_end',a.window_end));
 END LOOP;
 result:=jsonb_build_object('leases',leases,'budget',to_jsonb(u)-'owner_id');
 UPDATE clipintel_private.operations op SET result=claim_due.result WHERE op.owner_id=selected AND op.operation_id='claim:'||(request->>'invocation_id');
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.reserve_quota(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;q clipintel_private.quota_bindings%ROWTYPE;d clipintel_private.quota_days%ROWTYPE;r clipintel_private.quota_reservations%ROWTYPE;result jsonb;day date:=(clock_timestamp() AT TIME ZONE 'America/Los_Angeles')::date;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner','monitor']);
 PERFORM clipintel_private.require_keys(request,ARRAY['project_reference','endpoint','operation_id','work_id','lease_id','fence','limit_units'],ARRAY['project_reference','endpoint','operation_id']);
 result:=clipintel_private.begin_operation(selected,request->>'operation_id','quota-reserve',request,clock_timestamp()+interval '2 days');
 IF result IS NOT NULL THEN RETURN clipintel_private.reply(selected,result);END IF;
 SELECT * INTO q FROM clipintel_private.quota_bindings WHERE owner_id=selected AND project_reference=request->>'project_reference' FOR UPDATE;
 IF NOT FOUND OR q.mode<>'cloud' THEN RAISE EXCEPTION 'Coordinated quota unavailable' USING ERRCODE='40001';END IF;
 IF request ? 'limit_units' AND (request->>'limit_units')::integer<1 THEN RAISE EXCEPTION 'Invalid quota ceiling';END IF;
 IF q.rate_reset>clock_timestamp() AND q.rate_remaining<=0 THEN RAISE EXCEPTION 'Provider rate limited' USING ERRCODE='54000';END IF;
 IF request ? 'lease_id' AND NOT EXISTS(SELECT 1 FROM clipintel_private.accounts a WHERE a.owner_id=selected AND a.lease_id=(request->>'lease_id')::uuid AND a.work_id=(request->>'work_id')::uuid AND a.fence=(request->>'fence')::bigint AND a.lease_until>clock_timestamp() AND a.state='running' AND a.project_reference=q.project_reference) THEN RAISE EXCEPTION 'Stale quota lease';END IF;
 INSERT INTO clipintel_private.quota_days(owner_id,project_reference,quota_day) VALUES(selected,q.project_reference,day) ON CONFLICT DO NOTHING;
 SELECT * INTO d FROM clipintel_private.quota_days WHERE owner_id=selected AND project_reference=q.project_reference AND quota_day=day FOR UPDATE;
 IF d.reserved_units+d.attempted_units>=least(q.limit_units,coalesce((request->>'limit_units')::integer,8000),8000) THEN RAISE EXCEPTION 'Quota exhausted' USING ERRCODE='54000';END IF;
 INSERT INTO clipintel_private.quota_reservations(owner_id,project_reference,quota_day,operation_id,endpoint,generation,lease_id,work_id) VALUES(selected,q.project_reference,day,request->>'operation_id',request->>'endpoint',q.generation,(request->>'lease_id')::uuid,(request->>'work_id')::uuid) RETURNING * INTO r;
 UPDATE clipintel_private.quota_days SET reserved_units=reserved_units+1 WHERE owner_id=selected AND project_reference=q.project_reference AND quota_day=day;
 UPDATE clipintel_private.quota_bindings SET rate_remaining=CASE WHEN rate_reset>clock_timestamp() THEN greatest(0,rate_remaining-1) ELSE rate_remaining END WHERE owner_id=selected AND project_reference=q.project_reference;
 result:=jsonb_build_object('reservation_id',r.reservation_id,'project_reference',r.project_reference,'quota_day',r.quota_day,'endpoint',r.endpoint,'units',r.units,'generation',r.generation);
 UPDATE clipintel_private.operations op SET result=reserve_quota.result WHERE op.owner_id=selected AND op.operation_id=request->>'operation_id';
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.record_attempt(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;r clipintel_private.quota_reservations%ROWTYPE;result jsonb;outcome text;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner','monitor']);
 PERFORM clipintel_private.require_keys(request,ARRAY['reservation_id','operation_id','project_reference','outcome','work_id','lease_id','fence'],ARRAY['reservation_id','operation_id']);
 result:=clipintel_private.begin_operation(selected,request->>'operation_id','quota-attempt',request,clock_timestamp()+interval '2 days');
 IF result IS NOT NULL THEN RETURN clipintel_private.reply(selected,result);END IF;
 SELECT * INTO r FROM clipintel_private.quota_reservations WHERE owner_id=selected AND reservation_id=(request->>'reservation_id')::uuid FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Reservation unavailable';END IF;
 outcome:=request->>'outcome';
 IF request ? 'project_reference' AND request->>'project_reference'<>r.project_reference OR outcome IS NOT NULL AND outcome !~ '^[a-z_-]{1,60}$' THEN RAISE EXCEPTION 'Invalid attempt outcome';END IF;
 IF r.state='reserved' AND outcome='cancelled-before-attempt' THEN
  UPDATE clipintel_private.quota_days SET reserved_units=reserved_units-1 WHERE owner_id=selected AND project_reference=r.project_reference AND quota_day=r.quota_day;
  UPDATE clipintel_private.quota_reservations SET state='released' WHERE owner_id=selected AND reservation_id=r.reservation_id;
 ELSIF r.state='released' AND (outcome IS NULL OR outcome='attempted') THEN RAISE EXCEPTION 'Released reservation';
 ELSIF r.state='reserved' THEN
  -- Accounting an uncertain attempt is allowed after revocation; initiating a
  -- new send requires the current generation and lease before provider I/O.
  IF outcome IS NULL OR outcome='attempted' THEN
   IF NOT EXISTS(SELECT 1 FROM clipintel_private.quota_bindings q WHERE q.owner_id=selected AND q.project_reference=r.project_reference AND q.mode='cloud' AND q.generation=r.generation) THEN RAISE EXCEPTION 'Stale quota generation';END IF;
   IF EXISTS(SELECT 1 FROM clipintel_private.authorities x JOIN clipintel_private.accounts a USING(owner_id,account_id) WHERE x.owner_id=selected AND a.project_reference=r.project_reference AND x.authority='quiescing') THEN RAISE EXCEPTION 'binding_pending';END IF;
   IF r.lease_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM clipintel_private.accounts a JOIN clipintel_private.authorities x USING(owner_id,account_id) WHERE a.owner_id=selected AND a.lease_id=r.lease_id AND a.work_id=r.work_id AND a.lease_id=(request->>'lease_id')::uuid AND a.work_id=(request->>'work_id')::uuid AND a.fence=(request->>'fence')::bigint AND a.lease_until>clock_timestamp() AND a.enabled AND a.policy_expires_at>clock_timestamp() AND x.authority='cloud') THEN RAISE EXCEPTION 'Stale attempt lease';END IF;
  END IF;
  UPDATE clipintel_private.quota_days SET reserved_units=reserved_units-1,attempted_units=attempted_units+1 WHERE owner_id=selected AND project_reference=r.project_reference AND quota_day=r.quota_day;
  UPDATE clipintel_private.quota_reservations SET state='attempted',attempted_at=clock_timestamp() WHERE owner_id=selected AND reservation_id=r.reservation_id;
  UPDATE clipintel_private.accounts SET provider_sent=true WHERE owner_id=selected AND lease_id=r.lease_id AND work_id=r.work_id;
 END IF;
 IF outcome IS NOT NULL AND outcome NOT IN('cancelled-before-attempt','attempted') THEN UPDATE clipintel_private.quota_reservations SET state='finished' WHERE owner_id=selected AND reservation_id=r.reservation_id AND state='attempted';END IF;
 result:=jsonb_build_object('accepted',true);
 UPDATE clipintel_private.operations op SET result=record_attempt.result WHERE op.owner_id=selected AND op.operation_id=request->>'operation_id';
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.commit_discovery(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;a clipintel_private.accounts%ROWTYPE;s clipintel_private.scopes%ROWTYPE;c clipintel_private.content_items%ROWTYPE;w clipintel_private.discovery_windows%ROWTYPE;next_window clipintel_private.discovery_windows%ROWTYPE;result jsonb;item jsonb;metadata jsonb;observed timestamptz;expiry timestamptz;event_id uuid;seq bigint;event_value jsonb;complete boolean;window_item_count integer;window_page_count integer;window_state text;next_provider_cursor text;midpoint timestamptz;has_gap boolean:=false;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['monitor']);
 PERFORM clipintel_private.require_keys(request,ARRAY['lease_id','fence','authority_generation','config_generation','operation_id','page','rate_limit'],ARRAY['lease_id','fence','authority_generation','config_generation','operation_id','page']);
 result:=clipintel_private.begin_operation(selected,request->>'operation_id','discovery',request,clock_timestamp()+interval '24 hours');
 IF result IS NOT NULL THEN RETURN clipintel_private.reply(selected,result);END IF;
 a:=clipintel_private.require_lease(selected,request);
 PERFORM clipintel_private.reserve_capacity(selected,octet_length(request::text)*6+65536);
 IF request ? 'rate_limit' THEN
  PERFORM clipintel_private.require_keys(request->'rate_limit',ARRAY['remaining','reset_at'],ARRAY['remaining','reset_at']);
  IF a.namespace<>'twitch' OR (request->'rate_limit'->>'remaining')::integer<0 OR (request->'rate_limit'->>'reset_at')::timestamptz>clock_timestamp()+interval '1 hour' THEN RAISE EXCEPTION 'Invalid pacing observation';END IF;
  UPDATE clipintel_private.quota_bindings SET rate_remaining=CASE WHEN rate_reset IS NULL OR rate_reset<(request->'rate_limit'->>'reset_at')::timestamptz THEN (request->'rate_limit'->>'remaining')::integer ELSE least(rate_remaining,(request->'rate_limit'->>'remaining')::integer) END,rate_reset=greatest(rate_reset,(request->'rate_limit'->>'reset_at')::timestamptz) WHERE owner_id=selected AND project_reference=a.project_reference;
 END IF;
 PERFORM clipintel_private.require_keys(request->'page',ARRAY['items','next_cursor','complete','observed_at'],ARRAY['items','next_cursor','complete','observed_at']);
 IF jsonb_typeof(request->'page'->'items')<>'array' OR jsonb_array_length(request->'page'->'items')>100 THEN RAISE EXCEPTION 'Provider page limit';END IF;
 observed:=(request->'page'->>'observed_at')::timestamptz;
 IF observed>clock_timestamp()+interval '30 seconds' OR observed<a.last_attempt-interval '30 seconds' THEN RAISE EXCEPTION 'Invalid observation clock';END IF;
 expiry:=least(a.policy_expires_at,a.expires_at,observed+CASE WHEN a.namespace='youtube' THEN interval '30 days' ELSE interval '24 hours' END);
 SELECT * INTO s FROM clipintel_private.scopes WHERE owner_id=selected AND account_id=a.account_id AND namespace=a.namespace AND policy_generation=a.policy_generation FOR UPDATE;
 IF NOT FOUND OR s.expires_at<=clock_timestamp() THEN RAISE EXCEPTION 'Scope expired';END IF;
 FOR item IN SELECT value FROM jsonb_array_elements(request->'page'->'items') LOOP
  PERFORM clipintel_private.require_keys(item,ARRAY['provider_content_id','url','title','created_at','duration','vod_id','vod_offset','language','view_count','availability'],ARRAY['provider_content_id','url','title','availability']);
  IF length(item->>'provider_content_id') NOT BETWEEN 1 AND 256 OR length(item->>'title')>4000 OR length(item->>'url')>4096 OR item->>'url' !~ '^https://[^/@[:space:]]+\.[^/@[:space:]]+/' OR item->>'availability' NOT IN('available','unavailable') OR (item->>'created_at')::timestamptz>observed THEN RAISE EXCEPTION 'Invalid content metadata';END IF;
  IF jsonb_typeof(item->'provider_content_id')<>'string' OR jsonb_typeof(item->'url')<>'string' OR jsonb_typeof(item->'title')<>'string' THEN RAISE EXCEPTION 'Invalid content strings';END IF;
  IF item ? 'duration' AND item->'duration'<>'null'::jsonb AND (jsonb_typeof(item->'duration')<>'number' OR (item->>'duration')::numeric<0)
  OR item ? 'vod_offset' AND item->'vod_offset'<>'null'::jsonb AND (jsonb_typeof(item->'vod_offset')<>'number' OR (item->>'vod_offset')::numeric<0)
  OR item ? 'view_count' AND item->'view_count'<>'null'::jsonb AND (jsonb_typeof(item->'view_count')<>'number' OR item->>'view_count' !~ '^[0-9]+$') THEN RAISE EXCEPTION 'Invalid content numbers';END IF;
  metadata:=item-'provider_content_id'-'created_at';
  IF NOT a.metrics_permitted THEN metadata:=metadata-'view_count';END IF;
  IF a.namespace='youtube' THEN metadata:=metadata-'vod_id'-'vod_offset';END IF;
  INSERT INTO clipintel_private.content_items(owner_id,account_id,namespace,provider_content_id,metadata,discovered_at,observed_at,expires_at,provenance)
  VALUES(selected,a.account_id,a.namespace,item->>'provider_content_id',metadata,observed,observed,expiry,a.provenance)
  ON CONFLICT(owner_id,namespace,provider_content_id) DO UPDATE SET metadata=CASE WHEN excluded.observed_at>=clipintel_private.content_items.observed_at THEN excluded.metadata ELSE clipintel_private.content_items.metadata END,observed_at=greatest(excluded.observed_at,clipintel_private.content_items.observed_at),expires_at=CASE WHEN excluded.observed_at>=clipintel_private.content_items.observed_at THEN excluded.expires_at ELSE clipintel_private.content_items.expires_at END RETURNING * INTO c;
  IF c.account_id<>a.account_id OR c.provenance<>a.provenance THEN RAISE EXCEPTION 'Content identity conflict';END IF;
  event_id:=gen_random_uuid();
  INSERT INTO clipintel_private.sync_events(owner_id,scope_id,event_id,event,observed_at,expires_at) VALUES(selected,s.scope_id,event_id,'{}',observed,expiry) RETURNING sequence INTO seq;
  event_value:=jsonb_build_object('id',event_id,'owner_id',selected,'scope_id',s.scope_id,'account_id',a.account_id,'namespace',a.namespace,'provider_content_id',c.provider_content_id,'config_generation',a.config_generation,'authority_generation',(request->>'authority_generation')::bigint,'policy_generation',a.policy_generation,'sequence',seq,'discovered_at',c.discovered_at,'observed_at',c.observed_at,'expires_at',c.expires_at,'created_at',item->'created_at','provenance',a.provenance,'metadata',c.metadata);
  IF octet_length(event_value::text)>16384 THEN RAISE EXCEPTION 'Event byte limit';END IF;
  UPDATE clipintel_private.sync_events SET event=event_value WHERE owner_id=selected AND scope_id=s.scope_id AND sequence=seq;
  UPDATE clipintel_private.scopes SET upper_watermark=seq WHERE owner_id=selected AND scope_id=s.scope_id;
 END LOOP;
 complete:=(request->'page'->>'complete')::boolean;
 next_provider_cursor:=request->'page'->>'next_cursor';
 IF complete IS DISTINCT FROM (next_provider_cursor IS NULL) THEN RAISE EXCEPTION 'Provider completion/cursor conflict';END IF;
 IF a.namespace='twitch' THEN
  SELECT * INTO w FROM clipintel_private.discovery_windows WHERE owner_id=selected AND window_id=a.current_window_id AND account_id=a.account_id AND state IN('pending','partial') FOR UPDATE;
  IF NOT FOUND OR w.expires_at<=clock_timestamp() THEN RAISE EXCEPTION 'Window checkpoint unavailable';END IF;
  window_item_count:=w.item_count+jsonb_array_length(request->'page'->'items');window_page_count:=w.page_count+1;
  window_state:=CASE WHEN complete THEN 'complete' ELSE 'partial' END;
  IF window_item_count>=900 OR window_page_count>=10 THEN
   next_provider_cursor:=NULL;
   IF w.ended_at-w.started_at<=interval '1 minute' THEN window_state:='coverage_gap';
   ELSE
    window_state:='split';midpoint:=date_trunc('minute',w.started_at+make_interval(mins=>floor(extract(epoch FROM w.ended_at-w.started_at)/120)::integer));
    INSERT INTO clipintel_private.discovery_windows(owner_id,account_id,parent_id,started_at,ended_at,observed_at,expires_at) VALUES(selected,a.account_id,w.window_id,w.started_at,midpoint,observed,w.expires_at),(selected,a.account_id,w.window_id,midpoint,w.ended_at,observed,w.expires_at) ON CONFLICT DO NOTHING;
   END IF;
  ELSIF next_provider_cursor IS NOT NULL AND w.seen_cursors ? next_provider_cursor THEN
   next_provider_cursor:=NULL;
   IF w.reset_count>=1 THEN window_state:='coverage_gap';
   ELSE
    UPDATE clipintel_private.discovery_windows SET reset_count=1,page_count=0,item_count=0,provider_cursor=NULL,seen_cursors='[]',state='partial' WHERE owner_id=selected AND window_id=w.window_id;
    window_item_count:=0;window_page_count:=0;
   END IF;
  END IF;
  UPDATE clipintel_private.discovery_windows SET provider_cursor=next_provider_cursor,page_count=window_page_count,item_count=window_item_count,state=window_state,seen_cursors=CASE WHEN next_provider_cursor IS NOT NULL THEN seen_cursors||jsonb_build_array(next_provider_cursor) ELSE seen_cursors END WHERE owner_id=selected AND window_id=w.window_id;
  SELECT * INTO next_window FROM clipintel_private.discovery_windows WHERE owner_id=selected AND account_id=a.account_id AND state IN('pending','partial') AND expires_at>clock_timestamp() ORDER BY started_at,window_id LIMIT 1;
  complete:=NOT FOUND;
  IF NOT complete THEN
   next_provider_cursor:=next_window.provider_cursor;
   UPDATE clipintel_private.accounts SET current_window_id=next_window.window_id,window_start=next_window.started_at,window_end=next_window.ended_at WHERE owner_id=selected AND account_id=a.account_id;
  ELSE
   UPDATE clipintel_private.accounts SET window_end=(SELECT max(ended_at) FROM clipintel_private.discovery_windows WHERE owner_id=selected AND account_id=a.account_id) WHERE owner_id=selected AND account_id=a.account_id;
  END IF;
  SELECT EXISTS(SELECT 1 FROM clipintel_private.discovery_windows WHERE owner_id=selected AND account_id=a.account_id AND state='coverage_gap' AND expires_at>clock_timestamp()) INTO has_gap;
 END IF;
 UPDATE clipintel_private.accounts SET provider_cursor=request->'page'->>'next_cursor',window_start=CASE WHEN complete THEN window_end-make_interval(mins=>coalesce((SELECT least(1440,greatest(1,(data->>'overlap_minutes')::integer)) FROM clipintel_private.config_records WHERE owner_id=selected AND kind='discovery_settings'),15)) ELSE window_start END,window_end=CASE WHEN complete THEN NULL ELSE window_end END,lease_until=NULL,state='pending',next_due=clock_timestamp()+CASE WHEN complete THEN make_interval(secs=>interval_seconds) ELSE interval '1 minute' END,last_success=CASE WHEN complete THEN clock_timestamp() ELSE last_success END,attempts=0,work_id=gen_random_uuid(),error_code=NULL WHERE owner_id=selected AND account_id=a.account_id;
 UPDATE clipintel_private.accounts SET provider_cursor=next_provider_cursor,error_code=CASE WHEN has_gap THEN 'coverage_gap' ELSE NULL END WHERE owner_id=selected AND account_id=a.account_id;
 result:=jsonb_build_object('accepted',true,'complete',complete,'next_cursor',next_provider_cursor,'coverage',CASE WHEN has_gap THEN 'gap' WHEN complete THEN 'complete' ELSE 'partial' END);
 UPDATE clipintel_private.operations op SET result=commit_discovery.result WHERE op.owner_id=selected AND op.operation_id=request->>'operation_id';
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.record_failure(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;a clipintel_private.accounts%ROWTYPE;result jsonb;retry_after timestamptz;delay integer;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['monitor']);
 PERFORM clipintel_private.require_keys(request,ARRAY['lease_id','fence','authority_generation','config_generation','operation_id','code','retry_at','permanent','rate_limit'],ARRAY['lease_id','fence','operation_id','code','permanent']);
 result:=clipintel_private.begin_operation(selected,request->>'operation_id','failure',request,clock_timestamp()+interval '24 hours');
 IF result IS NOT NULL THEN RETURN clipintel_private.reply(selected,result);END IF;
 SELECT * INTO a FROM clipintel_private.accounts WHERE owner_id=selected AND lease_id=(request->>'lease_id')::uuid FOR UPDATE;
 IF NOT FOUND OR a.fence<>(request->>'fence')::bigint THEN RAISE EXCEPTION 'Stale failure lease';END IF;
 IF request->>'code' !~ '^[a-z_]{1,60}$' THEN RAISE EXCEPTION 'Invalid failure code';END IF;
 IF request ? 'rate_limit' THEN
  PERFORM clipintel_private.require_keys(request->'rate_limit',ARRAY['remaining','reset_at'],ARRAY['remaining','reset_at']);
  IF a.namespace<>'twitch' OR (request->'rate_limit'->>'remaining')::integer<0 OR (request->'rate_limit'->>'reset_at')::timestamptz>clock_timestamp()+interval '1 hour' THEN RAISE EXCEPTION 'Invalid pacing observation';END IF;
  UPDATE clipintel_private.quota_bindings SET rate_remaining=CASE WHEN rate_reset IS NULL OR rate_reset<(request->'rate_limit'->>'reset_at')::timestamptz THEN (request->'rate_limit'->>'remaining')::integer ELSE least(rate_remaining,(request->'rate_limit'->>'remaining')::integer) END,rate_reset=greatest(rate_reset,(request->'rate_limit'->>'reset_at')::timestamptz) WHERE owner_id=selected AND project_reference=a.project_reference;
 END IF;
 delay:=least(1800,30*power(2,greatest(0,a.attempts-1))::integer);
 retry_after:=greatest(clock_timestamp()+make_interval(secs=>delay),(request->>'retry_at')::timestamptz);
 UPDATE clipintel_private.accounts SET lease_until=NULL,error_code=request->>'code',
 state=CASE WHEN (request->>'permanent')::boolean THEN 'blocked' WHEN request->>'code' IN('budget_yield','rate_limited','quota_exhausted') AND NOT provider_sent THEN 'pending' WHEN attempts>=5 THEN 'failed' ELSE 'pending' END,
 attempts=CASE WHEN request->>'code' IN('budget_yield','rate_limited','quota_exhausted') AND NOT provider_sent THEN greatest(0,attempts-1) ELSE attempts END,
 next_due=retry_after WHERE owner_id=selected AND account_id=a.account_id;
 result:=jsonb_build_object('accepted',true);
 UPDATE clipintel_private.operations op SET result=record_failure.result WHERE op.owner_id=selected AND op.operation_id=request->>'operation_id';
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.read_events(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;s clipintel_private.scopes%ROWTYPE;after_cursor bigint;upper_watermark bigint;next_cursor bigint;events jsonb:='[]';e record;result jsonb;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner']);
 PERFORM clipintel_private.require_keys(request,ARRAY['scope_id','stream_epoch','after_cursor','upper_watermark'],ARRAY['scope_id','after_cursor']);
 SELECT * INTO s FROM clipintel_private.scopes WHERE owner_id=selected AND scope_id=(request->>'scope_id')::uuid;
 IF NOT FOUND OR s.expires_at<=clock_timestamp() THEN RAISE EXCEPTION 'Scope unavailable';END IF;
 after_cursor:=(request->>'after_cursor')::bigint;upper_watermark:=coalesce((request->>'upper_watermark')::bigint,s.upper_watermark);
 IF after_cursor<s.event_floor OR after_cursor<0 OR upper_watermark>s.upper_watermark OR after_cursor>upper_watermark OR request ? 'stream_epoch' AND (request->>'stream_epoch')::uuid<>s.stream_epoch THEN RETURN clipintel_private.reply(selected,jsonb_build_object('status','resnapshot_required','scope_id',s.scope_id));END IF;
 next_cursor:=after_cursor;
 FOR e IN SELECT * FROM clipintel_private.sync_events WHERE owner_id=selected AND scope_id=s.scope_id AND sequence>after_cursor AND sequence<=upper_watermark ORDER BY sequence LIMIT 100 LOOP
  IF e.expires_at<=clock_timestamp() THEN RETURN clipintel_private.reply(selected,jsonb_build_object('status','resnapshot_required','scope_id',s.scope_id,'coverage','expired_gap'));END IF;
  IF octet_length((events||jsonb_build_array(e.event))::text)>245760 THEN EXIT;END IF;
  events:=events||jsonb_build_array(e.event);next_cursor:=e.sequence;
 END LOOP;
 result:=jsonb_build_object('schema_version',1,'owner_id',selected,'scope_id',s.scope_id,'stream_epoch',s.stream_epoch,'after_cursor',after_cursor,'upper_watermark',upper_watermark,'next_cursor',next_cursor,'events',events);
 IF octet_length(result::text)>262144 THEN RAISE EXCEPTION 'Sync page byte limit';END IF;
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.ack_events(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;s clipintel_private.scopes%ROWTYPE;old clipintel_private.sync_receipts%ROWTYPE;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner']);
 PERFORM clipintel_private.require_keys(request,ARRAY['scope_id','stream_epoch','cursor','digest'],ARRAY['scope_id','stream_epoch','cursor','digest']);
 SELECT * INTO s FROM clipintel_private.scopes WHERE owner_id=selected AND scope_id=(request->>'scope_id')::uuid FOR UPDATE;
 IF NOT FOUND OR s.expires_at<=clock_timestamp() OR s.stream_epoch<>(request->>'stream_epoch')::uuid OR (request->>'cursor')::bigint>s.upper_watermark OR (request->>'cursor')::bigint<s.event_floor OR request->>'digest' !~ '^[0-9a-f]{64}$' THEN RAISE EXCEPTION 'Invalid acknowledgement';END IF;
 SELECT * INTO old FROM clipintel_private.sync_receipts WHERE owner_id=selected AND scope_id=s.scope_id;
 IF FOUND AND ((request->>'cursor')::bigint<old.cursor OR (request->>'cursor')::bigint=old.cursor AND request->>'digest'<>old.digest) THEN RAISE EXCEPTION 'Acknowledgement conflict';END IF;
 INSERT INTO clipintel_private.sync_receipts VALUES(selected,s.scope_id,s.stream_epoch,(request->>'cursor')::bigint,request->>'digest',clock_timestamp(),s.expires_at) ON CONFLICT(owner_id,scope_id) DO UPDATE SET cursor=excluded.cursor,digest=excluded.digest,observed_at=excluded.observed_at;
 RETURN clipintel_private.reply(selected,jsonb_build_object('accepted',true,'cursor',(request->>'cursor')::bigint));
END $rpc$;

CREATE FUNCTION public.read_snapshot(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;s clipintel_private.scopes%ROWTYPE;result jsonb;events jsonb:='[]';e record;after_cursor bigint;upper_watermark bigint;next_cursor bigint;complete boolean:=true;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner']);
 PERFORM clipintel_private.require_keys(request,ARRAY['scope_id','stream_epoch','after_cursor','upper_watermark'],ARRAY['scope_id','after_cursor']);
 SELECT * INTO s FROM clipintel_private.scopes WHERE owner_id=selected AND scope_id=(request->>'scope_id')::uuid;
 IF NOT FOUND OR s.expires_at<=clock_timestamp() THEN RAISE EXCEPTION 'Snapshot scope unavailable';END IF;
 after_cursor:=0;
 IF request ? 'after_cursor' THEN after_cursor:=(request->>'after_cursor')::bigint;END IF;
 upper_watermark:=coalesce((request->>'upper_watermark')::bigint,s.upper_watermark);next_cursor:=after_cursor;
 IF after_cursor<0 OR after_cursor>upper_watermark OR upper_watermark>s.upper_watermark OR request ? 'stream_epoch' AND (request->>'stream_epoch')::uuid<>s.stream_epoch THEN RAISE EXCEPTION 'Snapshot cursor conflict';END IF;
 -- Latest lawful event per item at the fixed watermark; historical expiry is
 -- reported explicitly, never converted into a claim of complete old coverage.
 FOR e IN SELECT latest.* FROM (
  SELECT DISTINCT ON (event->>'provider_content_id') event,sequence
  FROM clipintel_private.sync_events WHERE owner_id=selected AND scope_id=s.scope_id AND sequence<=upper_watermark AND expires_at>clock_timestamp()
  ORDER BY event->>'provider_content_id',sequence DESC
 ) latest WHERE latest.sequence>after_cursor ORDER BY latest.sequence LOOP
  IF jsonb_array_length(events)>=100 OR octet_length((events||jsonb_build_array(e.event))::text)>245760 THEN complete:=false;EXIT;END IF;
  events:=events||jsonb_build_array(e.event);next_cursor:=e.sequence;
 END LOOP;
 IF complete THEN next_cursor:=upper_watermark;END IF;
 result:=jsonb_build_object('page',jsonb_build_object('schema_version',1,'owner_id',selected,'scope_id',s.scope_id,'stream_epoch',s.stream_epoch,'after_cursor',after_cursor,'upper_watermark',upper_watermark,'next_cursor',next_cursor,'events',events),'coverage','historical_gap','complete',complete);
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

CREATE FUNCTION public.read_health(request jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $rpc$
DECLARE selected uuid;result jsonb;
BEGIN
 selected:=clipintel_private.require_subject(ARRAY['owner','monitor']);
 PERFORM clipintel_private.require_keys(request,ARRAY[]::text[]);
 -- Renew an acknowledged local grant only while the server still owns its
 -- authority row; a partition or pending handoff cannot create local fallback.
 UPDATE clipintel_private.authorities SET grant_until=clock_timestamp()+interval '120 seconds' WHERE owner_id=selected AND authority='local' AND generation>0;
 SELECT jsonb_build_object('owner_id',selected,'server_time',clock_timestamp(),
 'authorities',coalesce((SELECT jsonb_agg(jsonb_build_object('owner_id',selected,'account_id',a.account_id,'authority',a.authority,'generation',a.generation,'server_time',clock_timestamp(),'grant_until',a.grant_until)) FROM clipintel_private.authorities a WHERE a.owner_id=selected),'[]'::jsonb),
 'quotas',coalesce((SELECT jsonb_agg((to_jsonb(q)-'owner_id'-'rate_remaining'-'rate_reset')||jsonb_build_object('quota_day',(clock_timestamp() AT TIME ZONE 'America/Los_Angeles')::date,'spent_watermark',greatest(CASE WHEN q.quota_day=(clock_timestamp() AT TIME ZONE 'America/Los_Angeles')::date THEN q.spent_watermark ELSE 0 END,coalesce(d.attempted_units+d.reserved_units,0)))) FROM clipintel_private.quota_bindings q LEFT JOIN clipintel_private.quota_days d ON d.owner_id=q.owner_id AND d.project_reference=q.project_reference AND d.quota_day=(clock_timestamp() AT TIME ZONE 'America/Los_Angeles')::date WHERE q.owner_id=selected),'[]'::jsonb),
 'budget',(SELECT to_jsonb(u)-'owner_id' FROM clipintel_private.usage u WHERE u.owner_id=selected),
 'scopes',coalesce((SELECT jsonb_agg(jsonb_build_object('scope_id',s.scope_id,'namespace',s.namespace,'account_id',s.account_id,'policy_generation',s.policy_generation,'stream_epoch',s.stream_epoch,'upper_watermark',s.upper_watermark,'expires_at',s.expires_at)) FROM clipintel_private.scopes s WHERE s.owner_id=selected AND s.expires_at>clock_timestamp()),'[]'::jsonb),
 'config_epoch',(SELECT config_epoch FROM clipintel_private.owners WHERE owner_id=selected)) INTO result;
 IF octet_length(result::text)>262144 THEN RAISE EXCEPTION 'Health page byte limit';END IF;
 RETURN clipintel_private.reply(selected,result);
END $rpc$;

REVOKE ALL ON ALL TABLES IN SCHEMA clipintel_private FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA clipintel_private FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL FUNCTIONS IN SCHEMA clipintel_private FROM PUBLIC, anon, authenticated;
REVOKE ALL ON FUNCTION public.stage_config(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.commit_config(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.transfer_authority(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.transfer_quota(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.claim_due(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.reserve_quota(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.record_attempt(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.commit_discovery(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.record_failure(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.read_events(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.ack_events(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.read_snapshot(jsonb) FROM PUBLIC, anon;
REVOKE ALL ON FUNCTION public.read_health(jsonb) FROM PUBLIC, anon;
GRANT EXECUTE ON FUNCTION public.stage_config(jsonb),public.commit_config(jsonb),public.transfer_authority(jsonb),public.transfer_quota(jsonb),public.claim_due(jsonb),public.reserve_quota(jsonb),public.record_attempt(jsonb),public.commit_discovery(jsonb),public.record_failure(jsonb),public.read_events(jsonb),public.ack_events(jsonb),public.read_snapshot(jsonb),public.read_health(jsonb) TO authenticated;
-- Fail closed even if the separate policy file has not yet been applied.
DO $rls$
DECLARE relation text;
BEGIN
 FOR relation IN SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='clipintel_private' LOOP
  EXECUTE format('ALTER TABLE clipintel_private.%I ENABLE ROW LEVEL SECURITY',relation);
  EXECUTE format('ALTER TABLE clipintel_private.%I FORCE ROW LEVEL SECURITY',relation);
 END LOOP;
END $rls$;
COMMIT;
