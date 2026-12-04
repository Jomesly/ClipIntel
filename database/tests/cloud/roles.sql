-- NOT RUN: opt-in actual Supabase/PostgreSQL test, disposable database only.
-- Run as migration owner after both schema files; every fixture is rolled back.
BEGIN;
INSERT INTO clipintel_private.owners(owner_id) VALUES
 ('10000000-0000-4000-8000-000000000001'),('10000000-0000-4000-8000-000000000002');
INSERT INTO clipintel_private.subject_bindings(subject_id,owner_id,capability,active) VALUES
 ('20000000-0000-4000-8000-000000000001','10000000-0000-4000-8000-000000000001','owner',true),
 ('20000000-0000-4000-8000-000000000002','10000000-0000-4000-8000-000000000001','monitor',true),
 ('20000000-0000-4000-8000-000000000003','10000000-0000-4000-8000-000000000002','owner',true);
SET LOCAL ROLE anon;
DO $assert$
BEGIN
 BEGIN PERFORM public.read_health('{}'); RAISE EXCEPTION 'anon RPC access unexpectedly succeeded';
 EXCEPTION WHEN insufficient_privilege THEN NULL;END;
 BEGIN PERFORM 1 FROM clipintel_private.subject_bindings;RAISE EXCEPTION 'anon mapping read unexpectedly succeeded';
 EXCEPTION WHEN insufficient_privilege THEN NULL;END;
END $assert$;
RESET ROLE;
SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000001',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000001','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
DECLARE result jsonb;
BEGIN
 result:=public.read_health('{}');
 IF result->>'owner_id'<>'10000000-0000-4000-8000-000000000001' THEN RAISE EXCEPTION 'Owner binding mismatch';END IF;
 BEGIN PERFORM public.read_health('{"owner_id":"10000000-0000-4000-8000-000000000002"}'); RAISE EXCEPTION 'Forged second_owner input succeeded';EXCEPTION WHEN invalid_parameter_value THEN NULL;END;
 BEGIN PERFORM public.claim_due('{"invocation_id":"30000000-0000-4000-8000-000000000001","limit":1}');RAISE EXCEPTION 'Owner acquired monitor capability';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
 BEGIN INSERT INTO clipintel_private.subject_bindings VALUES(gen_random_uuid(),'10000000-0000-4000-8000-000000000001','monitor',true);RAISE EXCEPTION 'Runtime self-binding succeeded';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
 BEGIN UPDATE clipintel_private.owners SET config_epoch=100;RAISE EXCEPTION 'Runtime direct DML succeeded';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
 BEGIN PERFORM 1 FROM clipintel_private.content_items c JOIN clipintel_private.accounts a USING(owner_id,account_id);RAISE EXCEPTION 'Runtime cross-owner join succeeded';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
END $assert$;
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000002',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000002','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
BEGIN
 PERFORM public.read_health('{}');
 BEGIN PERFORM public.commit_config('{"snapshot_id":"30000000-0000-4000-8000-000000000001","expected_epoch":0}');RAISE EXCEPTION 'Monitor modified configuration';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
 BEGIN PERFORM public.transfer_authority('{"account_id":"30000000-0000-4000-8000-000000000001","target":"cloud","expected_generation":0,"operation_id":"fixture","drain_until":"2030-01-01T00:00:00Z"}');RAISE EXCEPTION 'Monitor changed authority';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
END $assert$;
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000003',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000003','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
BEGIN
 IF public.read_health('{}')->>'owner_id'<>'10000000-0000-4000-8000-000000000002' THEN RAISE EXCEPTION 'second_owner saw wrong owner';END IF;
END $assert$;
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000099',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000099','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
BEGIN
 BEGIN PERFORM public.read_health('{}');RAISE EXCEPTION 'unmapped subject authenticated';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
END $assert$;
RESET ROLE;
UPDATE clipintel_private.subject_bindings SET active=false WHERE subject_id='20000000-0000-4000-8000-000000000001';
SET LOCAL ROLE authenticated;
SELECT set_config('request.jwt.claim.sub','20000000-0000-4000-8000-000000000001',true);
SELECT set_config('request.jwt.claims',jsonb_build_object('sub','20000000-0000-4000-8000-000000000001','role','authenticated','exp',extract(epoch FROM clock_timestamp()+interval '1 hour'))::text,true);
DO $assert$
BEGIN
 BEGIN PERFORM public.read_health('{}');RAISE EXCEPTION 'revoked subject retained access';EXCEPTION WHEN insufficient_privilege THEN NULL;END;
END $assert$;
RESET ROLE;
ROLLBACK;
