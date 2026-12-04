"""Identity previews cannot outlive the authority that fetched their account."""
from clipintel.adapters.base import ProviderAccount
from test_discovery_api import connected, source


def test_identity_preview_discards_result_after_authorization_change(connected, monkeypatch):
    app, client, adapter = connected
    current = ['before']
    monkeypatch.setattr(app.state.discovery, 'authorization_generation', lambda: current[0])
    def resolve(_source):
        current[0] = 'after'
        return ProviderAccount('1001', 'fixture_one', 'Labeled fixture')
    monkeypatch.setattr(adapter, 'resolve', resolve)
    record = source(client)
    response = client.post('/api/v1/discovery/bindings/preview',
        json={'source_id': record['id'], 'expected_revision': 1})
    assert response.status_code == 409
    with app.state.discovery.store() as store:
        assert store.bindings() == []


def test_identity_confirmation_rejects_changed_authorization(connected, monkeypatch):
    app, client, _ = connected
    current = ['before']
    monkeypatch.setattr(app.state.discovery, 'authorization_generation', lambda: current[0])
    record = source(client)
    preview = client.post('/api/v1/discovery/bindings/preview',
        json={'source_id': record['id'], 'expected_revision': 1}).json()
    current[0] = 'after'
    response = client.post('/api/v1/discovery/bindings/confirm', json={
        'preview_id': preview['preview_id'], 'digest': preview['digest'],
        'expected_revision': 1, 'enabled': True})
    assert response.status_code == 409
    with app.state.discovery.store() as store:
        assert store.bindings() == []
