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
