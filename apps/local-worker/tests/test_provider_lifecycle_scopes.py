"""Scoped fixture erasure preserves independent user-authored manual fields."""
from datetime import timedelta
from uuid import uuid4

from clipintel.discovery.lifecycle import DiscoveryLifecycle
from clipintel.discovery.models import stamp
from clipintel.discovery.retention import RetentionPolicy
from clipintel.discovery.youtube_policy import YouTubeCachePolicy
from test_discovery_read_policy import populated
from test_discovery_migration import NOW


def test_lifecycle_scope_excludes_other_provider_and_keeps_manual(store):
    discovery = populated(store, fixture=True)
    manual_id = str(uuid4())
    content = store.conn.execute('SELECT id FROM content_items').fetchone()[0]
    store.conn.execute('INSERT INTO manual_links(id,owner_id,url,canonical_identity,title,notes,discovered_at,discovery_date,discovery_time,origin) '
        'VALUES(?,?,?,?,?,?,?,?,?,?)', (manual_id, store.owner_id, 'https://example.com/user-video', 'https://example.com/user-video',
        'Independently typed', 'Human notes', stamp(NOW), '2026-11-30', '000000', 'user'))
    store.conn.execute('INSERT INTO manual_content_references VALUES(?,?,?)', (store.owner_id, manual_id, content))
    empty = DiscoveryLifecycle(discovery, YouTubeCachePolicy(), namespace='youtube').preview(NOW+timedelta(days=2))
    assert empty['counts'] == {}
    preview = DiscoveryLifecycle(discovery, RetentionPolicy(), namespace='twitch').preview(NOW+timedelta(days=2))
    assert preview['counts']['manual_content_references'] == 1
    assert 'manual_links' not in preview['counts']
    assert store.conn.execute('SELECT title FROM manual_links').fetchone()[0] == 'Independently typed'
