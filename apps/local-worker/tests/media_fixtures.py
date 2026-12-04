"""Synthetic metadata only; never enables real accounts or reads user media."""
import importlib
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from clipintel.management.service import ManagementService

NOW = datetime(2026, 12, 4, 15, 59, 59, tzinfo=timezone.utc)


def component(name):
    try:
        return importlib.import_module('clipintel.' + name)
    except ModuleNotFoundError as error:
        if error.name.startswith('clipintel.'):
            pytest.fail(f'Planned media foundation is missing: {name}')
        raise


def source_fixture(store, *, group=False):
    manager = ManagementService(store)
    platform = manager.create_platform({'display_name':'Fixture platform'})
    creator = manager.create_creator({'display_name':'Fixture Creator'})
    group_row = manager.create_group({'display_name':'Fixture Group'}) if group else None
    source = manager.upsert_source({'platform_id':platform['id'],'label':'Fixture source','url':'https://example.com/fixture-'+uuid4().hex,
        'creator_ids':[creator['id']], 'group_ids':[group_row['id']] if group else [],
        'ownership':'group-owned' if group else 'creator-owned'})
    return manager, source, creator, group_row


def grant(manager, source, *, kind, mechanism='local-import', scope=None, **overrides):
    data = {'kind':kind, 'status':'VERIFIED', 'mechanism':mechanism,
        'scope':scope or ('local-copy' if kind=='acquisition' else 'edit-repost'),
        'evidence_reference':'synthetic-rights-fixture', 'checked_at':NOW.isoformat(), **overrides}
    updated = manager.add_permission(source['id'],data,source['revision'])
    row = manager.db.execute('SELECT id FROM permission_evidence WHERE owner_id=? AND source_id=? AND revision=?',(manager.owner,source['id'],updated['revision'])).fetchone()
    return updated, row[0]
