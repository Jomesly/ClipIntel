"""Wire trust boundaries; all identifiers and payloads are synthetic."""
import json
from datetime import datetime, timezone
from uuid import uuid4
import pytest

NOW = datetime(2026, 11, 29, 16, tzinfo=timezone.utc)
OWNER = '00000000-0000-4000-8000-000000000001'
SCOPE = '00000000-0000-4000-8000-000000000002'
ACCOUNT = '00000000-0000-4000-8000-000000000003'


def event(**changes):
    data = dict(id=str(uuid4()), owner_id=OWNER, scope_id=SCOPE, account_id=ACCOUNT,
        namespace='twitch', provider_content_id='synthetic-one', config_generation='a'*64,
        authority_generation=1, policy_generation='fixture-v1', sequence=1,
        discovered_at='2026-11-29T15:59:59Z', observed_at='2026-11-29T16:00:00Z',
        expires_at='2026-11-30T16:00:00Z', provenance='fixture',
        metadata={'url':'https://clips.twitch.tv/SyntheticOne','title':'Synthetic fixture'})
    data.update(changes)
    return data


def page(events=None, **changes):
    data=dict(schema_version=1, owner_id=OWNER, scope_id=SCOPE, stream_epoch='epoch-one',
        after_cursor=0, upper_watermark=1, next_cursor=1, events=events or [event()])
    data.update(changes)
    return data


def parse(data):
    from clipintel.synchronization.models import parse_page
    return parse_page(json.dumps(data).encode(), OWNER, NOW)


def test_metadata_normalizes_utc_without_inventing_optional_fields():
    parsed=parse(page())
    assert parsed.events[0].metadata.duration is None
    assert parsed.events[0].metadata.vod_offset is None
    assert parsed.events[0].discovered_at.isoformat()=='2026-11-29T15:59:59+00:00'


@pytest.mark.parametrize('changes',[
    {'schema_version':2}, {'owner_id':str(uuid4())}, {'api_key':'sentinel'},
    {'events':[event(metadata={'url':'https://clips.twitch.tv/SyntheticOne','title':'fixture','local_path':'C:/secret'})]},
    {'events':[event(metadata={'url':'http://127.0.0.1/private','title':'fixture'})]},
    {'events':[event(observed_at='2026-11-29T16:01:00Z')]},
    {'events':[event(discovered_at='2026-11-29T16:00:00')]},
    {'events':[event(metadata={'url':'https://clips.twitch.tv/SyntheticOne','title':'x'*17000})]},
    {'events':[event(owner_id=str(uuid4()))]},
    {'events':[event(scope_id=str(uuid4()))]},
    {'events':[event(sequence=2)]},
    {'next_cursor':0},
])
def test_envelope_rejects_unauthorized_or_unbounded_input(changes):
    with pytest.raises(ValueError):parse(page(**changes))


def test_wire_size_and_event_count_are_bounded_before_apply():
    from clipintel.synchronization.models import parse_page
    with pytest.raises(ValueError):parse_page(b' '*262145, OWNER, NOW)
    with pytest.raises(ValueError):parse(page([event(sequence=n) for n in range(1,102)],upper_watermark=101,next_cursor=101))


def test_sequence_gaps_are_valid_but_unsorted_events_are_not():
    assert len(parse(page([event(sequence=2),event(sequence=9)],upper_watermark=9,next_cursor=9)).events)==2
    with pytest.raises(ValueError):parse(page([event(sequence=9),event(sequence=2)],upper_watermark=9,next_cursor=9))


@pytest.mark.parametrize('field,value',[('id',{'token':'sentinel'}),('revision',True),('display_name',{'password':'sentinel'}),('active','yes')])
def test_configuration_values_are_typed_not_arbitrary_nested_payloads(field,value):
    from clipintel.synchronization.models import ConfigChunk
    data={'id':str(uuid4()),'revision':1,'display_name':'Synthetic','active':True};data[field]=value
    with pytest.raises(ValueError):ConfigChunk(snapshot_id=str(uuid4()),owner_id=OWNER,epoch=1,index=0,total=1,digest='a'*64,records=[{'kind':'groups','data':data}])
