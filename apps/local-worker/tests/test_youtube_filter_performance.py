"""Selective video filters retain semantics without per-video graph lookups."""
from uuid import uuid4

import pytest

from clipintel.discovery.models import stamp
from clipintel.discovery.youtube_store import YouTubeStore
from clipintel.management.errors import ManagementError
from clipintel.management.service import ManagementService
from clipintel.management.store import open_store
from test_discovery_migration import NOW
from test_discovery_read_performance import large_graph
from test_youtube_scheduler import channel


def filtered_graph(store, count=2000):
    discovery = large_graph(store, count)
    youtube, manager = YouTubeStore(discovery), ManagementService(store)
    first = dict(store.conn.execute('SELECT b.*,s.platform_id FROM source_bindings b JOIN sources s ON s.id=b.source_id WHERE b.owner_id=?', (store.owner_id,)).fetchone())
    creator_a = store.conn.execute('SELECT creator_id FROM source_creators WHERE source_id=?', (first['source_id'],)).fetchone()[0]
    group_a = manager.create_group({'display_name': 'Synthetic selected group'})
    manager.set_association(first['source_id'], 'group', group_a['id'], True, 1)
    creator_b = manager.create_creator({'display_name': 'Synthetic alternate creator'})
    source_b = manager.upsert_source({'platform_id': first['platform_id'], 'label': 'Synthetic alternate source',
        'url': 'https://www.youtube.com/@alternate', 'creator_ids': [creator_b['id']]})
    binding_b = youtube.bind_channel(source_b['id'], channel(), source_b['revision'], NOW)
    identifiers = [r[0] for r in store.conn.execute('SELECT id FROM content_items ORDER BY id DESC')]
    selected = identifiers[:max(2, count//20)]
    with store.transaction():
        store.conn.executemany('UPDATE content_source_observations SET binding_id=? WHERE content_id=?',
            [(binding_b['id'], ident) for ident in identifiers[len(selected):]])
    return youtube, first, creator_a, group_a['id'], binding_b, creator_b['id'], selected


@pytest.mark.parametrize('field', ['source_id', 'creator_id', 'group_id'])
def test_selective_filter_avoids_per_video_observation_lookup(store, field):
    youtube, binding, creator, group, _, _, selected = filtered_graph(store)
    value = {'source_id': binding['source_id'], 'creator_id': creator, 'group_id': group}[field]
    steps = [0]

    def progress():
        steps[0] += 100
        return 0

    store.conn.set_progress_handler(progress, 100)
    try:
        page = youtube.videos(limit=50, now=NOW, **{field: value})
    finally:
        store.conn.set_progress_handler(None, 0)
    assert page['total'] == len(selected)
    assert [item['id'] for item in page['items']] == selected[:50]
    assert steps[0] < 80_000, f'{field} required {steps[0]} SQLite VM steps'


def test_filters_intersect_independent_historical_bindings_and_current_associations(store):
    youtube, first, _, _, alternate, creator_b, selected = filtered_graph(store, count=40)
    ident = selected[0]
    original = store.conn.execute('SELECT observed_at,run_id FROM content_source_observations WHERE content_id=?', (ident,)).fetchone()
    store.conn.execute('INSERT INTO content_source_observations(owner_id,content_id,binding_id,observed_at,run_id) VALUES(?,?,?,?,?)',
        (store.owner_id, ident, alternate['id'], *original))
    # Discovery attribution remains on a historical binding, while source B's
    # current creator association supplies a separate intersection predicate.
    store.conn.execute('UPDATE source_bindings SET valid_to=? WHERE id=?', (stamp(NOW), first['id']))
    result = youtube.videos(source_id=first['source_id'], creator_id=creator_b, now=NOW)
    assert result['total'] == 1 and result['items'][0]['id'] == ident
    store.conn.execute('UPDATE source_creators SET valid_to=? WHERE source_id=?', (stamp(NOW), alternate['source_id']))
    assert youtube.videos(source_id=first['source_id'], creator_id=creator_b, now=NOW)['total'] == 0


def test_filtered_keyset_owner_date_and_expiry_are_preserved(store):
    youtube, first, creator, _, _, _, selected = filtered_graph(store, count=100)
    first_page = youtube.videos(source_id=first['source_id'], creator_id=creator, limit=2, now=NOW)
    second_page = youtube.videos(source_id=first['source_id'], creator_id=creator, limit=2, now=NOW, cursor=first_page['next_cursor'])
    assert [r['id'] for r in first_page['items']+second_page['items']] == selected[:4]
    assert first_page['total'] == second_page['total'] == len(selected)
    assert youtube.videos(source_id=first['source_id'], discovery_date='2026-11-30', now=NOW)['total'] == len(selected)
    assert youtube.videos(source_id=first['source_id'], discovery_date='2026-11-29', now=NOW)['total'] == 0
    store.conn.execute('UPDATE content_items SET expires_at=? WHERE id=?', (stamp(NOW), selected[-1]))
    assert youtube.videos(source_id=first['source_id'], now=NOW)['total'] == len(selected)-1
    with pytest.raises(ManagementError):
        youtube.videos(creator_id=creator, cursor=first_page['next_cursor'], now=NOW)
    other = open_store(store.path, str(uuid4()))
    try:
        from clipintel.discovery.store import DiscoveryStore
        foreign = YouTubeStore(DiscoveryStore(other, provenance='fixture'))
        assert foreign.videos(source_id=first['source_id'], creator_id=creator, now=NOW)['total'] == 0
        with pytest.raises(ManagementError):
            foreign.videos(source_id=first['source_id'], creator_id=creator, cursor=first_page['next_cursor'], now=NOW)
    finally:
        other.close()
