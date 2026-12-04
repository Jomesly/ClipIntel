-- NOT RUN: post-restore assertions on an approved disposable PostgreSQL restore.
-- A dump/restore command is intentionally absent: resource/path approval is separate.
BEGIN;
DO $assert$
DECLARE relation record;rpc record;
BEGIN
 FOR relation IN SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='clipintel_private' AND c.relkind='r' LOOP
  IF NOT relation.relrowsecurity OR NOT relation.relforcerowsecurity THEN RAISE EXCEPTION 'Restored table lacks RLS: %',relation.relname;END IF;
  IF has_table_privilege('anon','clipintel_private.'||relation.relname,'SELECT,INSERT,UPDATE,DELETE') OR has_table_privilege('authenticated','clipintel_private.'||relation.relname,'SELECT,INSERT,UPDATE,DELETE') THEN RAISE EXCEPTION 'Restored direct runtime grant: %',relation.relname;END IF;
 END LOOP;
 FOR rpc IN SELECT p.oid,p.proname,p.prosecdef,p.proconfig FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public' AND p.proname IN('stage_config','commit_config','transfer_authority','transfer_quota','claim_due','reserve_quota','record_attempt','commit_discovery','record_failure','read_events','ack_events','read_snapshot','read_health') LOOP
  IF has_function_privilege('anon',rpc.oid,'EXECUTE') THEN RAISE EXCEPTION 'Restored anon execute: %',rpc.proname;END IF;
  IF NOT rpc.prosecdef OR NOT ('search_path=""'=ANY(rpc.proconfig)) THEN RAISE EXCEPTION 'Restored unsafe function: %',rpc.proname;END IF;
 END LOOP;
 -- Refuse to treat expired provider copies as a valid live restore. This does
 -- not erase them; approved lifecycle and external recovery reconciliation must run.
 IF EXISTS(SELECT 1 FROM clipintel_private.accounts WHERE expires_at<=clock_timestamp() OR policy_expires_at<=clock_timestamp()) OR EXISTS(SELECT 1 FROM clipintel_private.sync_events WHERE expires_at<=clock_timestamp()) THEN RAISE EXCEPTION 'Restored provider data requires lifecycle reconciliation';END IF;
 IF EXISTS(SELECT 1 FROM clipintel_private.authorities WHERE authority='quiescing') THEN RAISE EXCEPTION 'Restored pending authority requires external reconciliation';END IF;
END $assert$;
ROLLBACK;
