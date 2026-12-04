"""Opaque keyset cursors are bound to the owner and exact filter query."""
from uuid import uuid4

import pytest

from clipintel.management.errors import ManagementError
from clipintel.management.store import open_store
from test_youtube_scheduler import setup_youtube, commit, page
from test_discovery_migration import NOW


def test_youtube_cursors_reject_cross_owner_replay(store):
    first,_,_,_=setup_youtube(store)
    lease=first.claim_uploads_due(NOW,'fixture-first')
    commit(first,lease,page('one','two'))
    cursor=first.videos(limit=1,now=NOW)['next_cursor']
    second_store=open_store(store.path,str(uuid4()))
    try:
        second,_,_,_=setup_youtube(second_store)
        lease=second.claim_uploads_due(NOW,'fixture-second')
        commit(second,lease,page('three','four'))
        with pytest.raises(ManagementError) as error:
            second.videos(limit=1,cursor=cursor,now=NOW)
        assert error.value.status == 422
    finally:
        second_store.close()
