"""Bounded benchmark exercises real sync; no direct SQL content population."""
import importlib.util
from pathlib import Path
import sys
import pytest


def benchmark():
    path=Path(__file__).resolve().parents[3]/'tools/phase4/benchmark_sync.py'
    spec=importlib.util.spec_from_file_location('clipintel_phase4_capacity',path)
    module=importlib.util.module_from_spec(spec)
    sys.modules[spec.name]=module
    spec.loader.exec_module(module)
    return module


def test_small_capacity_workload_persists_real_merge_replay_dates_and_backup():
    module=benchmark();directory=module.create_directory('unit-real-merge')
    result=module.measure_workload(directory,accounts=3,event_count=12,query_samples=3)
    assert result['fixture'] is True and result['provider_requests']==0
    assert result['counts']['contents']==12 and result['counts']['aliases']==12
    assert result['replay']['replayed_events']==12 and result['replay']['inserted_events']==0
    assert result['restart']['identities_preserved'] and result['backup']['identities_preserved']
    assert result['fairness']['served_accounts']==3 and result['fairness']['pass']
    assert result['dates']['2026-11-28']==6 and result['dates']['2026-11-29']==6
    assert result['integrity']=='ok' and result['foreign_key_errors']==0
    assert result['query_p95_under_2_seconds']
    assert result['disk']['main_bytes']>0 and result['disk']['backup_bytes']>0
    assert result['artifact_budget']['retained_bytes']<=128*1024*1024


def test_transport_profile_waits_and_counts_both_rpc_directions():
    module=benchmark();profile=module.TransportProfile(rtt_seconds=.001,bits_per_second=8000)
    profile.exchange({'x':1},{'y':2})
    assert profile.requests==1 and profile.request_bytes==7 and profile.response_bytes==7
    assert profile.requested_sleep_seconds==pytest.approx(.015)
    assert profile.actual_sleep_seconds>=.015


def test_capacity_runtime_exercises_config_ack_fair_drain_and_real_restart():
    module=benchmark();directory=module.create_directory('unit-runtime-drain')
    result=module.measure_workload(directory,accounts=12,event_count=24,query_samples=2,
        profile=module.TransportProfile(.001,10_000_000),runtime=True,continuation_seconds=.001)
    cold=result['runtime_cold']
    assert cold['inserted_events']==24 and cold['turns']>=2
    assert cold['config_committed_before_read'] and cold['pending_ack']==0
    assert cold['pending_config']==0 and cold['state']=='fixture'
    assert cold['transport']['requests']>=16
    assert cold['all_scope_cursors_complete'] and cold['continuation_wait_seconds']>=.001
    assert result['pass'] and result['replay']['replayed_events']==24


def test_artifact_budget_refuses_work_before_creating_a_database():
    module=benchmark();directory=module.create_directory('unit-budget-refusal')
    with pytest.raises(module.CapacityStop):
        module.measure_workload(directory,accounts=2,event_count=4,budget=module.ArtifactBudget(limit_bytes=1))
    assert not list(directory.rglob('*.sqlite3'))


def test_benchmark_refuses_paths_outside_approved_artifact_scope():
    module=benchmark()
    with pytest.raises(ValueError):module.artifact_path(Path(__file__).resolve().parents[3]/'tools')


def test_capacity_archives_only_verified_closed_generated_databases():
    module=benchmark();directory=module.create_directory('unit-archive')
    result=module.measure_workload(directory,accounts=2,event_count=4,query_samples=1)
    archived=module.archive_closed_artifacts(directory)
    assert archived['verified'] and len(archived['entries'])==2
    assert archived['original_bytes']==result['disk_after_close']['all_files_bytes']
    assert archived['compressed_bytes']<archived['original_bytes']
    for entry in archived['entries']:
        assert entry['original_sha256']==entry['restored_sha256']
        assert not Path(entry['original_path']).exists()
        assert Path(entry['archive_path']).is_file()
    with pytest.raises(ValueError):module.archive_closed_artifacts(Path(__file__).resolve().parents[3]/'tools')


def test_active_directory_budget_reconciles_static_pool_changes():
    module=benchmark();directory=module.create_directory('unit-static-pool')
    budget=module.ArtifactBudget(active_directory=directory);before=budget.retained()
    (directory/'active.json').write_text('{}',encoding='utf-8')
    assert budget.retained()==before+2
    assert budget.summary()['static_pool_reconciled']
    other=module.create_directory('unit-unexpected-writer')
    (other/'unexpected.json').write_text('{}',encoding='utf-8')
    with pytest.raises(module.CapacityStop):budget.summary()
