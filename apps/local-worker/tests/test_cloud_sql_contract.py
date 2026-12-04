"""Static preparation checks only; these never establish PostgreSQL/RLS acceptance."""
from pathlib import Path
import re
import pytest

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / 'database/migrations/cloud/0001_monitoring.sql'
POLICY = ROOT / 'database/policies/cloud/monitoring.sql'
RPCS = ('stage_config','commit_config','transfer_authority','transfer_quota','claim_due',
        'reserve_quota','record_attempt','commit_discovery','record_failure','read_events',
        'ack_events','read_snapshot','read_health')


def migration():
    assert MIGRATION.is_file(), 'Versioned cloud schema has not been prepared'
    return MIGRATION.read_text(encoding='utf-8')


def body(name):
    sql = migration()
    match = re.search(r'CREATE FUNCTION public\.'+name+r'\(request jsonb\).*?AS \$rpc\$(.*?)\$rpc\$;', sql, re.S)
    assert match, f'Missing narrow RPC {name}'
    return match.group(1)


def test_every_rpc_is_owner_bound_and_rejects_unknown_request_fields():
    sql = migration()
    for rpc in RPCS:
        text = body(rpc)
        assert 'clipintel_private.require_subject(' in text
        assert 'clipintel_private.require_keys(request,' in text
        assert "request->>'owner_id'" not in text
    assert 'auth.uid()' in sql
    assert 'subject_bindings' in sql


def test_definer_functions_pin_search_path_and_default_execution_is_revoked():
    sql = migration()
    functions = re.findall(r'CREATE FUNCTION (.*?)\$\w+\$;', sql, re.S)
    assert functions
    for function in functions:
        if 'SECURITY DEFINER' in function:
            assert "SET search_path = ''" in function
    assert 'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA clipintel_private FROM PUBLIC, anon, authenticated' in sql
    for rpc in RPCS:
        assert f'REVOKE ALL ON FUNCTION public.{rpc}(jsonb) FROM PUBLIC, anon' in sql


def test_private_tables_have_rls_and_no_runtime_direct_grants():
    sql = migration()
    tables = re.findall(r'CREATE TABLE clipintel_private\.(\w+)', sql)
    assert len(tables) >= 13
    policy = POLICY.read_text(encoding='utf-8')
    for table in tables:
        assert f'ALTER TABLE clipintel_private.{table} ENABLE ROW LEVEL SECURITY' in policy
        assert f'ALTER TABLE clipintel_private.{table} FORCE ROW LEVEL SECURITY' in policy
    assert 'REVOKE ALL ON ALL TABLES IN SCHEMA clipintel_private FROM PUBLIC, anon, authenticated' in sql
    assert not re.search(r'GRANT\s+(?:ALL|INSERT|UPDATE|DELETE|SELECT).*?ON.*?clipintel_private',sql,re.I)


def test_claim_and_commit_use_server_time_lock_fences_and_durable_attempts():
    claim = body('claim_due'); commit = body('commit_discovery'); failure = body('record_failure')
    assert 'FOR UPDATE OF poll SKIP LOCKED' in claim
    assert 'clock_timestamp()' in claim
    for field in ('lease_id','fence','authority_generation','config_generation'):
        assert field in commit
    assert 'lease_until' in commit and 'clock_timestamp()' in commit
    assert 'attempts < 5' in claim
    assert 'attempts=attempts+1' in claim
    assert 'retry_at' in failure and 'retry_after' in failure


def test_config_publish_is_atomic_complete_and_revision_fenced():
    text = body('commit_config')
    for term in ('expected_epoch','snapshot_id','count(*)','digest','config_epoch','FOR UPDATE'):
        assert term in text
    assert 'DELETE FROM clipintel_private.config_records' in text
    assert 'INSERT INTO clipintel_private.config_records' in text
    assert 'require_config_record' in migration()


def test_handoff_waits_for_permits_and_cannot_fall_back_on_timeout():
    text = body('transfer_authority')
    for term in ('quiescing','drain_until','lease_until','expected_generation','operation_id','generation'):
        assert term in text
    assert "interval '30 seconds'" in text
    assert 'FOR UPDATE' in text


def test_project_quota_uses_pacific_day_conservative_transfer_and_idempotency():
    sql = migration()
    for term in ('America/Los_Angeles','8000','reserved_units','attempted_units','spent_watermark','request_digest'):
        assert term in sql
    assert 'FOR UPDATE' in body('reserve_quota')
    assert 'greatest(' in body('transfer_quota')
    assert 'operation_id' in body('record_attempt')


def test_events_are_independent_scopes_bounded_and_do_not_publish_human_state():
    sql = migration(); text=body('read_events')
    for term in ('scope_id','stream_epoch','upper_watermark','next_cursor','resnapshot_required','expires_at'):
        assert term in text
    assert '100' in text and '262144' in text
    assert '16384' in sql and '65536' in sql
    assert not re.search(r'\b(?:media_path|review_state|render_state|publication_state|access_token|refresh_token|api_key)\b',sql)


@pytest.mark.parametrize('name',['roles','transactions','restore'])
def test_real_engine_assertions_exist_and_are_honestly_marked_unrun(name):
    file=ROOT/f'database/tests/cloud/{name}.sql'
    assert file.is_file(),f'Missing actual-engine assertion fixture {name}'
    text=file.read_text(encoding='utf-8')
    assert 'NOT RUN' in text and 'ROLLBACK;' in text
    assert 'RAISE EXCEPTION' in text
    if name=='roles':
        for term in ('anon','authenticated','request.jwt.claim.sub','second_owner','monitor','unmapped','revok'):
            assert term in text


def test_composite_ownership_and_lifecycle_clocks_are_explicit():
    sql=migration()
    assert sql.count('FOREIGN KEY (owner_id,')>=5
    assert 'UNIQUE (owner_id, namespace, provider_content_id)' in sql
    assert 'events_scope_sequence' in sql and 'accounts_due' in sql and 'events_expiry' in sql
    assert 'observed_at timestamptz' in sql and 'expires_at timestamptz' in sql


def test_quota_attempts_fence_sends_but_can_account_for_uncertain_old_generations():
    reserve=body('reserve_quota');attempt=body('record_attempt')
    for field in ('limit_units','lease_id','work_id','fence'):
        assert field in reserve
    for field in ('project_reference','outcome','lease_id','work_id','fence','cancelled-before-attempt'):
        assert field in attempt
    assert 'rate_remaining' in reserve and 'rate_reset' in reserve
    assert 'rate_limit' in body('commit_discovery')


def test_successful_partial_page_rotates_work_without_exhausting_future_pages():
    commit=body('commit_discovery')
    assert "attempts=0,work_id=gen_random_uuid()" in commit
    assert 'provider_cursor=' in commit


def test_strict_json_null_is_rejected_and_claim_aliases_do_not_shadow_records():
    sql=migration()
    assert "jsonb_typeof(value) IS DISTINCT FROM 'object'" in sql
    assert 'FOR UPDATE OF poll SKIP LOCKED' in body('claim_due')
    assert 'handoff_now' in body('transfer_authority')


def test_failure_persists_pacing_without_charging_a_no_send_retry():
    failure=body('record_failure')
    assert 'rate_limit' in failure
    assert "IN('budget_yield','rate_limited','quota_exhausted')" in failure
    assert 'NOT provider_sent' in failure


def test_current_snapshot_uses_latest_content_events_with_an_explicit_gap():
    snapshot=body('read_snapshot')
    assert 'DISTINCT ON' in snapshot
    assert "'coverage','historical_gap'" in snapshot
    assert "'complete'" in snapshot
    assert 'public.read_events(' not in snapshot


def test_cloud_writes_and_reply_bytes_reserve_shared_measured_capacity():
    sql=migration()
    assert 'pg_database_size(current_database())' in sql
    assert 'clipintel:global-capacity' in sql
    for name in ('stage_config','commit_config','commit_discovery'):
        assert 'clipintel_private.reserve_capacity(' in body(name)
    assert 'egress_bytes=egress_bytes+' in sql
    for name in RPCS:
        assert 'clipintel_private.reply(selected,' in body(name)


def test_local_attempt_marker_is_fenced_and_health_preserves_current_spend():
    attempt=body('record_attempt');health=body('read_health')
    assert "outcome IS NULL OR outcome='attempted'" in attempt
    assert 'd.attempted_units+d.reserved_units' in health
    assert 'binding_pending' in attempt


def test_cloud_envelopes_anchor_discovery_no_later_than_observation():
    commit=body('commit_discovery')
    assert 'metadata,observed,observed,expiry' in commit
    assert 'Invalid content numbers' in commit
    assert 'provider_cursor' in body('commit_config')


def test_quota_retry_floor_does_not_block_coordination_and_read_health_is_bounded():
    sql=migration()
    assert 'measured>=usage_row.database_limit_bytes*0.9' in sql
    assert 'operation_id=operation_id' not in sql
    assert 'jsonb_array_length' in body('commit_discovery')
    assert 'clock_timestamp()' in body('read_health')


def test_monitor_mirror_matches_typed_local_binding_and_checkpoint_contract():
    sql=migration()
    for term in ('binding_ids','source_ids',"'cursor','uploads_playlist_id','window_start','window_end'",'604800'):
        assert term in sql
    publish=body('commit_config')
    assert "data->'checkpoint'->>'uploads_playlist_id'" in publish
    assert "data->'checkpoint'->>'cursor'" in publish


def test_twitch_initial_window_is_server_owned_and_resumable():
    claim=body('claim_due')
    assert "a.namespace='twitch'" in claim
    assert 'window_start=coalesce(window_start,' in claim
    assert 'window_end=coalesce(window_end,' in claim
    assert 'window_start=CASE WHEN complete THEN window_end' in body('commit_discovery')


def test_twitch_dense_windows_split_at_minute_boundaries_and_report_terminal_gap():
    sql=migration();commit=body('commit_discovery');claim=body('claim_due')
    assert 'CREATE TABLE clipintel_private.discovery_windows' in sql
    for term in ('window_item_count>=900','window_page_count>=10',"interval '1 minute'",'coverage_gap','split','parent_id'):
        assert term in commit
    assert "date_trunc('minute'" in commit
    assert "state IN('pending','partial')" in claim
    assert 'reset_count' in commit and 'seen_cursors' in commit
    assert "'twitch-client'" in body('commit_config')


def test_snapshot_preparation_exposes_fixed_page_chain_and_completion_flags():
    snapshot=body('read_snapshot')
    assert "'page',jsonb_build_object('schema_version',1" in snapshot
    assert "'complete',complete" in snapshot
    assert 'next_cursor:=upper_watermark' in snapshot
    assert 'after_cursor:=0' in snapshot


def test_replayed_configuration_chunk_reports_first_missing_index():
    stage=body('stage_config')
    assert "'next_index'" in stage
    assert 'generate_series(0,' in stage
    assert 'expires_at>clock_timestamp()' in stage


def test_stage_gap_search_is_bounded_by_stored_chunks_and_expired_stage_can_resume():
    stage=body('stage_config')
    assert 'least((request->>' in stage and 'SELECT count(*)' in stage
    assert 'DO UPDATE SET expires_at=' in stage
    assert "'Snapshot policy expired'" in migration()
