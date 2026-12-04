"""Python and Worker adapters consume the same labeled provider fixture."""
import json
from pathlib import Path
from datetime import datetime,timezone
from clipintel.adapters.twitch import TwitchAdapter
from clipintel.adapters.youtube import YouTubeAdapter
from clipintel.discovery.models import utc


def test_shared_provider_golden_normalization_without_youtube_metrics():
    raw=json.loads((Path(__file__).resolve().parents[3]/'tests/fixtures/synchronization/worker-golden-v1.json').read_text())
    twitch=TwitchAdapter._item(raw['twitch']['data'][0],requested_account='1234');expected=raw['expected_twitch']
    assert twitch.provider_id==expected['provider_content_id'] and twitch.url==expected['url']
    assert twitch.title==expected['title'] and twitch.duration==expected['duration'] and twitch.view_count==expected['view_count']
    assert twitch.vod_id is None and twitch.vod_offset is None and twitch.created_at==utc(expected['created_at'])
    video=YouTubeAdapter(None,clock=lambda:datetime.now(timezone.utc))._video(raw['youtube_details']['items'][0])
    assert video.video_id==raw['expected_youtube']['provider_content_id'] and video.duration_seconds==raw['expected_youtube']['duration']
    assert not hasattr(video,'view_count') and raw['expected_youtube']['view_count'] is None
