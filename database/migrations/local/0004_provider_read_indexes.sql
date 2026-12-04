-- Bounded provider read barriers: no rows, policies or cache times are changed.
-- Partial invalid-clock predicates deliberately match access._canonical_timestamp
-- and the combined invalid probes. They keep malformed data fail-closed without
-- calculating validity or joining provider scope for every healthy cached row.
CREATE INDEX content_cache_observed ON content_items(owner_id,COALESCE(refreshed_at,acquired_at));
CREATE INDEX content_cache_acquired ON content_items(owner_id,acquired_at);
CREATE INDEX content_cache_invalid_observed ON content_items(owner_id,adapter_namespace) WHERE
 NOT (typeof(COALESCE(refreshed_at,acquired_at))='text' AND COALESCE(refreshed_at,acquired_at) GLOB '????-??-??T??:??:??.??????+00:00' AND julianday(COALESCE(refreshed_at,acquired_at)) IS NOT NULL)
 OR NOT (typeof(expires_at)='text' AND expires_at GLOB '????-??-??T??:??:??.??????+00:00' AND julianday(expires_at) IS NOT NULL);
CREATE INDEX content_cache_invalid_acquired ON content_items(owner_id,adapter_namespace) WHERE
 NOT (typeof(acquired_at)='text' AND acquired_at GLOB '????-??-??T??:??:??.??????+00:00' AND julianday(acquired_at) IS NOT NULL)
 OR NOT (typeof(expires_at)='text' AND expires_at GLOB '????-??-??T??:??:??.??????+00:00' AND julianday(expires_at) IS NOT NULL);
CREATE INDEX content_provider_provenance ON content_items(owner_id,adapter_namespace) WHERE provenance!='fixture';
CREATE INDEX observation_cache_observed ON content_source_observations(owner_id,observed_at);
CREATE INDEX observation_cache_invalid ON content_source_observations(owner_id) WHERE
 NOT (typeof(observed_at)='text' AND observed_at GLOB '????-??-??T??:??:??.??????+00:00' AND julianday(observed_at) IS NOT NULL);
CREATE INDEX youtube_details_observed ON youtube_video_details(owner_id,observed_at);
CREATE INDEX youtube_details_invalid ON youtube_video_details(owner_id) WHERE
 NOT (typeof(observed_at)='text' AND observed_at GLOB '????-??-??T??:??:??.??????+00:00' AND julianday(observed_at) IS NOT NULL)
 OR NOT (typeof(expires_at)='text' AND expires_at GLOB '????-??-??T??:??:??.??????+00:00' AND julianday(expires_at) IS NOT NULL);
