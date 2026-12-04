-- PREPARED ONLY: real PostgreSQL/RLS acceptance NOT RUN.
-- No direct runtime table privileges. RPCs recheck the active subject mapping.
-- Operator must verify the migration owner's BYPASSRLS semantics in actual engine tests.
BEGIN;
ALTER TABLE clipintel_private.owners ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.owners FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.subject_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.subject_bindings FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.config_staging ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.config_staging FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.config_records ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.config_records FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.accounts ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.accounts FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.authorities ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.authorities FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.discovery_windows ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.discovery_windows FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.quota_bindings ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.quota_bindings FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.quota_days ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.quota_days FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.quota_reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.quota_reservations FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.operations ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.operations FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.scopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.scopes FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.content_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.content_items FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.sync_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.sync_events FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.sync_receipts ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.sync_receipts FORCE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.usage ENABLE ROW LEVEL SECURITY;
ALTER TABLE clipintel_private.usage FORCE ROW LEVEL SECURITY;
-- Deliberately no anon/authenticated table policies or grants. Only the narrowly
-- guarded definer RPCs expose data; an accidental future SELECT grant still sees
-- zero rows until a separately reviewed policy is introduced.
REVOKE ALL ON ALL TABLES IN SCHEMA clipintel_private FROM PUBLIC, anon, authenticated;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA clipintel_private FROM PUBLIC, anon, authenticated;
COMMIT;
