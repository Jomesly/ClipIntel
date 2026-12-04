-- NOT RUN: actual PostgreSQL assertions, isolated disposable database only.
BEGIN;
INSERT INTO clipintel_private.owners(owner_id,collection_enabled) VALUES('10000000-0000-4000-8000-000000000011',true);
INSERT INTO clipintel_private.subject_bindings VALUES('20000000-0000-4000-8000-000000000011','10000000-0000-4000-8000-000000000011','owner',true);
INSERT INTO clipintel_private.subject_bindings VALUES('20000000-0000-4000-8000-000000000012','10000000-0000-4000-8000-000000000011','monitor',true);
INSERT INTO clipintel_private.usage VALUES('10000000-0000-4000-8000-000000000011',clock_timestamp(),0,400000000,0,4000000000,20);
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000011',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000011','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
DECLARE request jsonb;first jsonb;second jsonb;reservation jsonb;
BEGIN
 request:=jsonb_build_object('project_reference','synthetic-project','mode','cloud','expected_generation',0,'operation_id','quota-transfer-1','quota_day',(clock_timestamp() AT TIME ZONE 'America/Los_Angeles')::date,'spent_watermark',7999,'limit_units',8000);
 first:=public.transfer_quota(request);second:=public.transfer_quota(request);
 IF first<>second OR (first->>'spent_watermark')::integer<>7999 THEN RAISE EXCEPTION 'Transfer replay changed quota';END IF;
 BEGIN PERFORM public.transfer_quota(request||'{"spent_watermark":0}');RAISE EXCEPTION 'Mutated operation accepted';EXCEPTION WHEN serialization_failure THEN NULL;END;
 reservation:=public.reserve_quota('{"project_reference":"synthetic-project","endpoint":"videos","operation_id":"reserve-1"}');
 IF public.reserve_quota('{"project_reference":"synthetic-project","endpoint":"videos","operation_id":"reserve-1"}')<>reservation THEN RAISE EXCEPTION 'Reservation not idempotent';END IF;
 PERFORM public.record_attempt(jsonb_build_object('reservation_id',reservation->>'reservation_id','operation_id','attempt-1'));
 PERFORM public.record_attempt(jsonb_build_object('reservation_id',reservation->>'reservation_id','operation_id','attempt-1'));
 BEGIN PERFORM public.reserve_quota('{"project_reference":"synthetic-project","endpoint":"videos","operation_id":"reserve-2"}');RAISE EXCEPTION 'Exceeded project quota';EXCEPTION WHEN program_limit_exceeded THEN NULL;END;
 IF (SELECT attempted_units FROM clipintel_private.quota_days WHERE owner_id='10000000-0000-4000-8000-000000000011' AND project_reference='synthetic-project')<>8000 THEN RAISE EXCEPTION 'Attempt charged incorrectly';END IF;
END $assert$;
INSERT INTO clipintel_private.accounts(owner_id,account_id,namespace,provider_account_id,config_generation,policy_generation,policy_expires_at,observed_at,expires_at,provenance,enabled,window_start,window_end)
VALUES('10000000-0000-4000-8000-000000000011','30000000-0000-4000-8000-000000000011','twitch','synthetic-account',repeat('a',64),'synthetic-v1',clock_timestamp()+interval '1 day',clock_timestamp(),clock_timestamp()+interval '1 day','fixture',true,clock_timestamp()-interval '1 hour',clock_timestamp());
INSERT INTO clipintel_private.authorities(owner_id,account_id,authority,generation,grant_until) VALUES('10000000-0000-4000-8000-000000000011','30000000-0000-4000-8000-000000000011','cloud',1,clock_timestamp()+interval '120 seconds');
INSERT INTO clipintel_private.scopes(owner_id,account_id,namespace,policy_generation,observed_at,expires_at,provenance) VALUES('10000000-0000-4000-8000-000000000011','30000000-0000-4000-8000-000000000011','twitch','synthetic-v1',clock_timestamp(),clock_timestamp()+interval '1 day','fixture');
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000012',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000012','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
DECLARE claimed jsonb;lease jsonb;commit_request jsonb;result jsonb;old_work uuid;new_work uuid;scope_id uuid;
BEGIN
 claimed:=public.claim_due('{"invocation_id":"40000000-0000-4000-8000-000000000011","limit":1}');
 IF jsonb_array_length(claimed->'leases')<>1 THEN RAISE EXCEPTION 'Due account not claimed';END IF;
 lease:=claimed->'leases'->0;old_work:=(lease->>'work_id')::uuid;scope_id:=(lease->>'scope_id')::uuid;
 IF public.claim_due('{"invocation_id":"40000000-0000-4000-8000-000000000011","limit":1}')<>claimed THEN RAISE EXCEPTION 'Duplicate Cron changed lease';END IF;
 IF jsonb_array_length(public.claim_due('{"invocation_id":"40000000-0000-4000-8000-000000000012","limit":1}')->'leases')<>0 THEN RAISE EXCEPTION 'Overlapping claim succeeded';END IF;
 commit_request:=jsonb_build_object('lease_id',lease->'lease_id','fence',lease->'fence','authority_generation',1,'config_generation',repeat('a',64),'operation_id','synthetic-commit-1','page',jsonb_build_object('items',jsonb_build_array(jsonb_build_object('provider_content_id','synthetic-item','url','https://clips.twitch.tv/SyntheticFixture','title','Fixture only','availability','available')),'next_cursor','synthetic-next','complete',false,'observed_at',clock_timestamp()));
 BEGIN PERFORM public.commit_discovery(commit_request||'{"fence":999}');RAISE EXCEPTION 'Stale fence committed';EXCEPTION WHEN serialization_failure THEN NULL;END;
 BEGIN PERFORM public.commit_discovery(commit_request||'{"authority_generation":999}');RAISE EXCEPTION 'Stale authority committed';EXCEPTION WHEN serialization_failure THEN NULL;END;
 result:=public.commit_discovery(commit_request);
 IF public.commit_discovery(commit_request)<>result THEN RAISE EXCEPTION 'Commit replay changed result';END IF;
 SELECT work_id INTO new_work FROM clipintel_private.accounts WHERE account_id='30000000-0000-4000-8000-000000000011' AND owner_id='10000000-0000-4000-8000-000000000011';
 IF new_work=old_work OR (SELECT attempts FROM clipintel_private.accounts WHERE account_id='30000000-0000-4000-8000-000000000011' AND owner_id='10000000-0000-4000-8000-000000000011')<>0 THEN RAISE EXCEPTION 'Successful partial page did not start a fresh bounded item';END IF;
 IF (SELECT count(*) FROM clipintel_private.content_items WHERE owner_id='10000000-0000-4000-8000-000000000011')<>1 OR (SELECT count(*) FROM clipintel_private.sync_events WHERE owner_id='10000000-0000-4000-8000-000000000011')<>1 THEN RAISE EXCEPTION 'Replay duplicated metadata';END IF;
END $assert$;
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000011',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000011','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
DECLARE scope uuid;page jsonb;request jsonb;records jsonb;digest text;
BEGIN
 SELECT scope_id INTO scope FROM clipintel_private.scopes WHERE owner_id='10000000-0000-4000-8000-000000000011';
 page:=public.read_events(jsonb_build_object('scope_id',scope,'after_cursor',0));
 IF jsonb_array_length(page->'events')<>1 OR (page->'events'->0->>'discovered_at')::timestamptz>(page->'events'->0->>'observed_at')::timestamptz THEN RAISE EXCEPTION 'Invalid synchronization envelope';END IF;
 records:='[{"kind":"groups","data":{"id":"50000000-0000-4000-8000-000000000011","revision":1,"display_name":"Fixture","storage_label":"Fixture","active":true}}]';digest:=clipintel_private.request_hash(records);
 request:=jsonb_build_object('snapshot_id','60000000-0000-4000-8000-000000000011','epoch',1,'index',0,'total',2,'digest',digest,'records',records);
 IF (public.stage_config(request)->>'next_index')::integer<>1 OR (public.stage_config(request)->>'next_index')::integer<>1 THEN RAISE EXCEPTION 'Replayed stage did not report first missing chunk';END IF;
 BEGIN PERFORM public.commit_config('{"snapshot_id":"60000000-0000-4000-8000-000000000011","expected_epoch":0}');RAISE EXCEPTION 'Incomplete snapshot published';EXCEPTION WHEN serialization_failure THEN NULL;END;
 IF (SELECT config_epoch FROM clipintel_private.owners WHERE owner_id='10000000-0000-4000-8000-000000000011')<>0 THEN RAISE EXCEPTION 'Failed configuration mutated epoch';END IF;
END $assert$;
-- Density/terminal-gap/cursor-cycle assertions exercise real SQL once an actual
-- approved engine exists. These are not executed by the Python static suite.
UPDATE clipintel_private.accounts SET enabled=true,next_due=clock_timestamp(),state='pending',window_start=date_trunc('minute',clock_timestamp())-interval '4 minutes',window_end=date_trunc('minute',clock_timestamp()) WHERE owner_id='10000000-0000-4000-8000-000000000011' AND account_id='30000000-0000-4000-8000-000000000011';
UPDATE clipintel_private.discovery_windows SET state='complete' WHERE owner_id='10000000-0000-4000-8000-000000000011';
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000012',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000012','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
DECLARE claimed jsonb;lease jsonb;payload jsonb;result jsonb;window_uuid uuid;children integer;
BEGIN
 claimed:=public.claim_due('{"invocation_id":"40000000-0000-4000-8000-000000000021","limit":1}');lease:=claimed->'leases'->0;
 SELECT current_window_id INTO window_uuid FROM clipintel_private.accounts WHERE owner_id='10000000-0000-4000-8000-000000000011' AND account_id='30000000-0000-4000-8000-000000000011';
 UPDATE clipintel_private.discovery_windows SET page_count=9 WHERE owner_id='10000000-0000-4000-8000-000000000011' AND window_id=window_uuid;
 payload:=jsonb_build_object('lease_id',lease->'lease_id','fence',lease->'fence','authority_generation',1,'config_generation',repeat('a',64),'operation_id','synthetic-density-1','page',jsonb_build_object('items','[]'::jsonb,'next_cursor','synthetic-page-10','complete',false,'observed_at',clock_timestamp()));
 result:=public.commit_discovery(payload);
 SELECT count(*) INTO children FROM clipintel_private.discovery_windows WHERE owner_id='10000000-0000-4000-8000-000000000011' AND parent_id=window_uuid AND ended_at-started_at=interval '2 minutes';
 IF children<>2 OR (SELECT state FROM clipintel_private.discovery_windows WHERE owner_id='10000000-0000-4000-8000-000000000011' AND window_id=window_uuid)<>'split' OR (result->>'complete')::boolean THEN RAISE EXCEPTION 'Dense four-minute window did not split into exact children';END IF;
 -- Force the next selected child to the one-minute density boundary.
 UPDATE clipintel_private.discovery_windows SET ended_at=started_at+interval '1 minute',item_count=900 WHERE owner_id='10000000-0000-4000-8000-000000000011' AND window_id=(SELECT current_window_id FROM clipintel_private.accounts WHERE owner_id='10000000-0000-4000-8000-000000000011' AND account_id='30000000-0000-4000-8000-000000000011');
 UPDATE clipintel_private.accounts SET next_due=clock_timestamp() WHERE owner_id='10000000-0000-4000-8000-000000000011' AND account_id='30000000-0000-4000-8000-000000000011';
 lease:=public.claim_due('{"invocation_id":"40000000-0000-4000-8000-000000000022","limit":1}')->'leases'->0;
 payload:=payload||jsonb_build_object('lease_id',lease->'lease_id','fence',lease->'fence','operation_id','synthetic-density-2','page',jsonb_build_object('items','[]'::jsonb,'next_cursor','dense-minute','complete',false,'observed_at',clock_timestamp()));
 result:=public.commit_discovery(payload);
 IF result->>'coverage'<>'gap' OR NOT EXISTS(SELECT 1 FROM clipintel_private.discovery_windows WHERE owner_id='10000000-0000-4000-8000-000000000011' AND state='coverage_gap') THEN RAISE EXCEPTION 'Dense one-minute window did not retain explicit gap';END IF;
END $assert$;
DO $assert$
BEGIN
 -- Different owners may use equal UUIDs only through their own composite parent.
 BEGIN INSERT INTO clipintel_private.authorities(owner_id,account_id) VALUES('10000000-0000-4000-8000-000000000011','30000000-0000-4000-8000-000000000099');RAISE EXCEPTION 'Cross-owner/missing account FK accepted';EXCEPTION WHEN foreign_key_violation THEN NULL;END;
END $assert$;
ROLLBACK;
