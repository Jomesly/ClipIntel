"""Separate versioned contracts leave management and Twitch schemas stable."""
import json
from pathlib import Path

from clipintel.discovery.manual_models import ManualInput, ManualOutput, ManualPageOutput, ManualPatch, SegmentInput
from clipintel.discovery.youtube_routes import VideoOutput, VideoPageOutput

ROOT = Path(__file__).resolve().parents[3]


def test_manual_contract_matches_models():
    schema=json.loads((ROOT/'packages/shared-types/manual-discovery.schema.json').read_text(encoding='utf-8'))
    assert schema['inputs'] == {m.__name__:m.model_json_schema() for m in (ManualInput,ManualPatch,SegmentInput)}
    assert schema['outputs'] == {m.__name__:m.model_json_schema() for m in (ManualOutput,ManualPageOutput)}
    assert schema['inputs']['ManualInput']['additionalProperties'] is False


def test_video_contract_has_no_candidate_score_or_fake_segment():
    schema=json.loads((ROOT/'packages/shared-types/youtube-discovery.schema.json').read_text(encoding='utf-8'))
    assert schema['outputs'] == {m.__name__:m.model_json_schema() for m in (VideoOutput,VideoPageOutput)}
    fields=schema['outputs']['VideoOutput']['properties']
    assert fields['highlight_state']['const'] == 'not-selected'
    assert not {'score','view_count','start_ms','end_ms'}.intersection(fields)
