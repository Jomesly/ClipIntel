"""Rights bind exact evidence, source revision, mechanism and declared scopes."""
from datetime import timedelta
from uuid import uuid4

import pytest

from media_fixtures import NOW, component, grant, source_fixture


def request(store, **patch):
    manager, source, creator, _ = source_fixture(store)
    source, acquisition = grant(manager,source,kind='acquisition')
    source, usage = grant(manager,source,kind='usage')
    values = dict(source_id=source['id'], expected_revision=source['revision'], mechanism='local-import',
                  acquisition_scope='local-copy', usage_scope='edit-repost', acquisition_evidence_id=acquisition, usage_evidence_id=usage)
    values.update(patch)
    model = component('acquisition.models').AcquisitionRequest
    return manager, source, creator, model(**values)


def test_explicit_current_acquisition_and_reuse_evidence_pass_without_files(store):
    _, source, _, data = request(store)
    policy = component('acquisition.policy').AcquisitionPolicy(store)
    result = policy.evaluate(data, NOW)
    assert result.status == 'PASS'
    assert set(result.evidence_ids) == {str(data.acquisition_evidence_id),str(data.usage_evidence_id)}
    assert result.revision == source['revision']


@pytest.mark.parametrize('field,value', [('mechanism','other-tool'),('acquisition_scope','unrelated'),('usage_scope','unrelated'),('acquisition_evidence_id',str(uuid4())),('usage_evidence_id',None)])
def test_wrong_mechanism_scope_or_unknown_evidence_stays_link_only(store,field,value):
    _, _, _, data = request(store,**{field:value})
    decision = component('acquisition.policy').AcquisitionPolicy(store).evaluate(data,NOW)
    assert decision.status != 'PASS'


@pytest.mark.parametrize('change', ['expiry','revocation','future','later-denial','stale-source','paused-source'])
def test_policy_rechecks_evidence_and_source_at_finalization(store, change):
    manager, source, _, data = request(store)
    policy = component('acquisition.policy').AcquisitionPolicy(store)
    assert policy.evaluate(data,NOW).status == 'PASS'
    later = NOW + timedelta(hours=1)
    if change in ('expiry','revocation','future'):
        field = {'expiry':'expires_at','revocation':'revoked_at','future':'checked_at'}[change]
        value = (NOW+timedelta(minutes=1)).isoformat()
        store.conn.execute(f'UPDATE permission_evidence SET {field}=? WHERE id=?',(value,str(data.usage_evidence_id)))
    elif change == 'later-denial':
        grant(manager,source,kind='usage',status='DENIED')
        data = data.model_copy(update={'expected_revision':source['revision']+1})
    elif change == 'paused-source':
        manager.set_active('sources',source['id'],False,source['revision'])
    else:
        store.conn.execute('UPDATE sources SET revision=revision+1 WHERE id=?',(source['id'],))
    assert policy.evaluate(data,NOW if change=='future' else later).status != 'PASS'


def test_latest_different_scope_does_not_invalidate_current_specific_grant(store):
    manager, source, _, data = request(store)
    updated, _ = grant(manager,source,kind='usage',scope='different-workflow',status='DENIED')
    data = data.model_copy(update={'expected_revision':updated['revision']})
    assert component('acquisition.policy').AcquisitionPolicy(store).evaluate(data,NOW).status == 'PASS'


@pytest.mark.parametrize('status',['DENIED','UNKNOWN'])
def test_later_source_wide_restriction_blocks_older_exact_grants(store,status):
    manager,source,_,data=request(store)
    updated=manager.add_permission(source['id'],{'kind':'usage','status':status,'checked_at':NOW.isoformat()},source['revision'])
    data=data.model_copy(update={'expected_revision':updated['revision']})
    assert component('acquisition.policy').AcquisitionPolicy(store).evaluate(data,NOW).status != 'PASS'


def test_group_storage_and_shared_ambiguity_require_explicit_current_owner(store):
    manager, source, creator, group = source_fixture(store,group=True)
    resolver = component('acquisition.policy').StorageOwnerResolver(store)
    owner = resolver.resolve(source['id'])
    assert (owner.kind,owner.entity_id,owner.label) == ('group',group['id'],group['storage_label'])
    independent = source_fixture(store)[1]
    assert resolver.resolve(independent['id']).kind == 'creator'
    second = manager.create_group({'display_name':'Another Fixture Group'})
    manager.set_association(source['id'],'group',second['id'],True,source['revision'])
    with pytest.raises(ValueError,match='ambiguous'):
        resolver.resolve(source['id'])
    assert resolver.resolve(source['id'],primary_kind='group',primary_id=group['id']).entity_id == group['id']
    with pytest.raises(ValueError):
        resolver.resolve(source['id'],primary_kind='creator',primary_id=str(uuid4()))


def test_group_only_channel_uses_group_attribution_without_inventing_a_person(store):
    manager,source,creator,group=source_fixture(store,group=True)
    manager.detach_source(source['id'],'creator',creator['id'],source['revision'])
    owner=component('acquisition.policy').StorageOwnerResolver(store).resolve(source['id'])
    assert owner.creator_labels == (group['storage_label'],)
    assert owner.attribution_kind == 'group'
    path=component('storage.paths').media_relative_path(owner.label,owner.creator_labels,NOW,str(uuid4()))
    assert path.name.startswith(group['storage_label']+'_235959_')
    assert creator['storage_label'] not in path.name


def test_source_pause_between_initial_read_and_evidence_completion_is_rechecked(store,monkeypatch):
    from clipintel.management.store import open_store
    manager,source,_,data=request(store)
    policy=component('acquisition.policy').AcquisitionPolicy(store)
    original_get=policy.manager.get
    paused=False
    def pause_after_initial_read(kind,identifier):
        nonlocal paused
        result=original_get(kind,identifier)
        if not paused:
            paused=True
            other=open_store(store.path,store.owner_id)
            try:
                from clipintel.management.service import ManagementService
                ManagementService(other).set_active('sources',source['id'],False,source['revision'])
            finally:other.close()
        return result
    monkeypatch.setattr(policy.manager,'get',pause_after_initial_read)
    assert policy.evaluate(data,NOW).status != 'PASS'


def test_source_free_local_profile_evaluates_dual_evidence_and_ownership_without_url(store, artifact_dir):
    policy_mod = component('acquisition.policy')
    models_mod = component('acquisition.models')
    store_mod = component('acquisition.store')
    from clipintel.management.service import ManagementService

    manager = ManagementService(store)
    group = manager.create_group({'display_name': 'Local Pack Group'})
    creator = manager.create_creator({'display_name': 'Local Pack Creator', 'group_ids': [group['id']], 'primary_storage_group_id': group['id']})
    import_root = artifact_dir / 'authorized-imports'
    import_root.mkdir()
    media_root = artifact_dir / 'media-lib'
    media_root.mkdir()
    repo = artifact_dir / 'separate-repo'

    profiles = store_mod.LocalProfileStore(store, repository=repo, visible_root=media_root)
    profile = profiles.create(
        label='Authorized Campaign Pack',
        import_root_path=import_root,
        entity_kind='group',
        entity_id=group['id'],
        creator_ids=[creator['id']],
        now=NOW,
    )
    assert store.conn.execute('SELECT count(*) FROM sources').fetchone()[0] == 0

    # Without evidence -> UNKNOWN.
    req_missing = models_mod.AcquisitionRequest(
        local_profile_id=profile['id'], expected_revision=profile['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
    )
    policy = policy_mod.AcquisitionPolicy(store)
    assert policy.evaluate(req_missing, NOW).status == 'UNKNOWN'

    profile, acq_id = profiles.add_evidence(
        profile['id'],
        {'kind': 'acquisition', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'local-copy',
         'evidence_reference': 'local-pack-acq-1', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    profile, use_id = profiles.add_evidence(
        profile['id'],
        {'kind': 'usage', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'edit-repost',
         'evidence_reference': 'local-pack-use-1', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    req_ok = models_mod.AcquisitionRequest(
        local_profile_id=profile['id'], expected_revision=profile['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )
    decision = policy.evaluate(req_ok, NOW)
    assert decision.status == 'PASS'
    assert set(decision.evidence_ids) == {acq_id, use_id}

    # Resolve storage owner without fabricating a source URL.
    owner = policy_mod.StorageOwnerResolver(store).resolve_local_profile(profile['id'])
    assert (owner.kind, owner.entity_id, owner.label) == ('group', group['id'], group['storage_label'])
    assert owner.creator_labels == (creator['storage_label'],)

    # Later profile-wide blank-scope DENIED blocks older exact grant.
    profile, _ = profiles.add_evidence(
        profile['id'],
        {'kind': 'usage', 'status': 'DENIED', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    assert policy.evaluate(req_ok.model_copy(update={'expected_revision': profile['revision']}), NOW).status == 'FAIL'

    # Pausing profile also fails closed; removing import root fails closed.
    profiles.set_active(profile['id'], False, profile['revision'])
    assert policy.evaluate(req_ok.model_copy(update={'expected_revision': profile['revision'] + 1}), NOW).status == 'FAIL'


def test_provider_clip_candidate_acquisition_fails_closed(store):
    from clipintel.discovery.store import DiscoveryStore
    manager, source, _, data = request(store)
    platform = manager.create_platform({'display_name': 'Twitch Provider Fixture', 'adapter_key': 'twitch'})
    tsource = manager.upsert_source({'platform_id': platform['id'], 'label': 'Twitch source',
                                     'url': 'https://www.twitch.tv/fixture_prov_media', 'creator_ids': [source['creator_ids'][0]]})
    tsource, acq = grant(manager, tsource, kind='acquisition')
    tsource, use = grant(manager, tsource, kind='usage')
    discovery = DiscoveryStore(store, provenance='fixture')
    discovery.bind_account(tsource['id'], {'provider_id': '3003', 'login': 'fixture_prov_media',
                           'display_name': 'Fixture', 'namespace': 'twitch'}, tsource['revision'], NOW, enabled=True)
    discovery.update_settings({'paused': False}, 1)
    lease = discovery.claim_due(NOW, 'fixture')
    window = discovery.next_window(lease)
    discovery.upsert_page(lease, {'items': [{'provider_id': 'ClipProv1', 'account_id': '3003',
        'url': 'https://clips.twitch.tv/ClipProv1', 'title': 'Fixture clip', 'created_at': NOW,
        'duration': 20, 'vod_id': None, 'vod_offset': None, 'view_count': 50}], 'next_cursor': None,
        'window_start': window['started_at'], 'window_end': window['ended_at']}, NOW,
        metrics_permitted=True, ranking_permitted=True)
    discovery.release(lease, NOW)
    cand_id = store.conn.execute('SELECT id FROM clip_candidates').fetchone()[0]
    model = component('acquisition.models').AcquisitionRequest
    req = model(source_id=tsource['id'], expected_revision=tsource['revision'], mechanism='local-import',
                acquisition_scope='local-copy', usage_scope='edit-repost',
                acquisition_evidence_id=acq, usage_evidence_id=use, candidate_id=cand_id)
    decision = component('acquisition.policy').AcquisitionPolicy(store).evaluate(req, NOW)
    assert decision.status == 'FAIL'
    assert 'provider_media_lifecycle_unimplemented' in decision.reasons


def test_local_profile_cannot_bypass_source_bound_denied_link_or_deactivated_owner(store, artifact_dir):
    from clipintel.discovery.manual import ManualDiscoveryService
    from clipintel.management.service import ManagementService
    policy_mod = component('acquisition.policy')
    models_mod = component('acquisition.models')
    store_mod = component('acquisition.store')

    manager = ManagementService(store)
    group = manager.create_group({'display_name': 'Bound Check Group'})
    creator = manager.create_creator({'display_name': 'Bound Check Creator', 'group_ids': [group['id']], 'primary_storage_group_id': group['id']})
    platform = manager.create_platform({'display_name': 'Denied Source Platform'})
    denied_src = manager.upsert_source({
        'platform_id': platform['id'], 'label': 'Denied source',
        'url': 'https://example.com/denied-src-' + uuid4().hex, 'creator_ids': [creator['id']],
    })
    manager.add_permission(denied_src['id'], {'kind': 'acquisition', 'status': 'DENIED', 'checked_at': NOW.isoformat()}, denied_src['revision'])
    link = ManualDiscoveryService(store).create(
        {'url': 'https://example.com/watch-' + uuid4().hex, 'source_id': denied_src['id']},
        'op-' + uuid4().hex, NOW,
    )

    import_root = artifact_dir / 'imp-bypass-test'
    import_root.mkdir()
    media_root = artifact_dir / 'med-bypass-test'
    media_root.mkdir()
    repo = artifact_dir / 'other-repo'
    # Register media_root in DB to test I1 overlap check when visible_root=None.
    inspected_med = component('storage.paths').inspect_root(media_root, repository=repo)
    store.conn.execute(
        'INSERT INTO media_roots(id,owner_id,root_path,root_identity,journal_id) VALUES(?,?,?,?,?)',
        (str(uuid4()), store.owner_id, str(inspected_med.path), inspected_med.identity, str(uuid4())),
    )

    profiles = store_mod.LocalProfileStore(store, repository=repo)
    # I1: Grouped creator MUST NOT be registered as entity_kind='creator', and import_root cannot overlap DB media_roots!
    with pytest.raises(ValueError, match='group'):
        profiles.create(label='Bad grouped creator', import_root_path=import_root, entity_kind='creator', entity_id=creator['id'], now=NOW)
    with pytest.raises(ValueError, match='visible'):
        profiles.create(label='Overlapping media root', import_root_path=media_root, entity_kind='group', entity_id=group['id'], creator_ids=[creator['id']], now=NOW)

    # M4: Creating local profile + evidence must NOT touch cloud sync_config_state epoch.
    epoch_before = store.conn.execute('SELECT COALESCE(max(epoch),0) FROM sync_config_state WHERE owner_id=?', (store.owner_id,)).fetchone()[0]
    profile = profiles.create(label='Valid group pack', import_root_path=import_root, entity_kind='group', entity_id=group['id'], creator_ids=[creator['id']], now=NOW)
    profile, acq_id = profiles.add_evidence(
        profile['id'],
        {'kind': 'acquisition', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'local-copy',
         'evidence_reference': 'pack-acq', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    profile, use_id = profiles.add_evidence(
        profile['id'],
        {'kind': 'usage', 'status': 'VERIFIED', 'mechanism': 'local-import', 'scope': 'edit-repost',
         'evidence_reference': 'pack-use', 'checked_at': NOW.isoformat()},
        profile['revision'],
    )
    epoch_after = store.conn.execute('SELECT COALESCE(max(epoch),0) FROM sync_config_state WHERE owner_id=?', (store.owner_id,)).fetchone()[0]
    assert epoch_after == epoch_before

    # C4: Source-bound manual_link cannot be authorized via local_profile_id!
    policy = policy_mod.AcquisitionPolicy(store)
    req_bypass = models_mod.AcquisitionRequest(
        local_profile_id=profile['id'], expected_revision=profile['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id, candidate_id=link['id'],
    )
    assert policy.evaluate(req_bypass, NOW).status == 'FAIL'

    # C4: Deactivating the bound group or creator MUST fail policy evaluation!
    req_plain = models_mod.AcquisitionRequest(
        local_profile_id=profile['id'], expected_revision=profile['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
        acquisition_evidence_id=acq_id, usage_evidence_id=use_id,
    )
    assert policy.evaluate(req_plain, NOW).status == 'PASS'
    manager.set_active('creators', creator['id'], False, creator['revision'])
    assert policy.evaluate(req_plain, NOW).status == 'FAIL'


def test_blank_verified_evidence_never_acts_as_wildcard_and_denial_beats_unknown(store):
    manager, source, _, data = request(store)
    # Insert a malformed VERIFIED row with blank mechanism/scope directly (I2 regression).
    blank_id = str(uuid4())
    store.conn.execute(
        "INSERT INTO permission_evidence(id,owner_id,source_id,kind,status,mechanism,scope,evidence_reference,checked_at,revision) "
        "VALUES(?,?,?,'usage','VERIFIED','','','ref',?,?)",
        (blank_id, store.owner_id, source['id'], NOW.isoformat(), source['revision'] + 5),
    )
    req_blank = data.model_copy(update={'usage_evidence_id': blank_id})
    decision = component('acquisition.policy').AcquisitionPolicy(store).evaluate(req_blank, NOW)
    assert decision.status != 'PASS'

    # Usage DENIED with acquisition UNKNOWN must return FAIL, not UNKNOWN!
    manager2, src2, _, _ = source_fixture(store)
    src2, _ = grant(manager2, src2, kind='usage', status='DENIED')
    req_mixed = component('acquisition.models').AcquisitionRequest(
        source_id=src2['id'], expected_revision=src2['revision'],
        mechanism='local-import', acquisition_scope='local-copy', usage_scope='edit-repost',
    )
    assert component('acquisition.policy').AcquisitionPolicy(store).evaluate(req_mixed, NOW).status == 'FAIL'
