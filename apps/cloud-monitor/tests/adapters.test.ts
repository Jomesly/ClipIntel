import { expect, test } from 'vitest';
import { discoverPage as twitchPage } from '../src/adapters/twitch';
import { discoverPage as youtubePage } from '../src/adapters/youtube';
import { fixtureDeps, fixtureGolden, lease, NOW } from './helpers';

test('Twitch normalization matches shared golden and preserves unknown VOD', async () => {
  const {deps,urls}=fixtureDeps(); const item=lease(); const page=await twitchPage(item,{...deps,request:async(endpoint,params)=>{urls.push(endpoint);return fixtureGolden.twitch;}});
  expect(page.items).toEqual([fixtureGolden.expected_twitch]); expect(page.next_cursor).toBe('cursor-two'); expect(page.complete).toBe(false);
});
test('Twitch wrong broadcaster is rejected before any commit', async () => {
  const {deps}=fixtureDeps();
  await expect(twitchPage(lease(),{...deps,request:async()=>({...fixtureGolden.twitch,data:[{...fixtureGolden.twitch.data[0],broadcaster_id:'999'}]})})).rejects.toThrow('identity_conflict');
});
test('revoked metric permission excludes statistics and provisional score', async () => {
  const {deps}=fixtureDeps(); const page=await twitchPage({...lease(),metrics_permitted:false,ranking_permitted:false},{...deps,request:async()=>fixtureGolden.twitch});
  expect(page.items[0].view_count).toBeNull(); expect(page.items[0]).not.toHaveProperty('score');
});
test('YouTube uploads and details yield a video link without invented highlight, Shorts or statistics', async () => {
  const {deps}=fixtureDeps();
  const page=await youtubePage(lease(1,'youtube'),{...deps,request:async endpoint=>endpoint==='playlistItems'?fixtureGolden.youtube_uploads:fixtureGolden.youtube_details});
  expect(page.items).toEqual([fixtureGolden.expected_youtube]); expect(page.next_cursor).toBe('uploads-two');
  expect(page.items[0]).not.toHaveProperty('is_short'); expect(page.items[0]).not.toHaveProperty('score'); expect(page.items[0].vod_offset).toBeNull();
});
test('YouTube playlist ownership mismatch rejects foreign source',async()=>{
  const {deps}=fixtureDeps();
  const bad=structuredClone(fixtureGolden.youtube_uploads); bad.items[0].snippet.channelId='UCother';
  await expect(youtubePage(lease(1,'youtube'),{...deps,request:async()=>bad})).rejects.toThrow('identity_conflict');
});
test('missing YouTube detail is explicit unavailable metadata, never a fabricated available clip', async()=>{
  const {deps}=fixtureDeps(); const page=await youtubePage(lease(1,'youtube'),{...deps,request:async endpoint=>endpoint==='playlistItems'?fixtureGolden.youtube_uploads:{items:[]}});
  expect(page.items[0].availability).toBe('unavailable'); expect(page.items[0].title).toBe(''); expect(page.items[0].duration).toBeNull();
});
test('future provider creation clock is invalid and cannot be committed',async()=>{
  const {deps}=fixtureDeps();const response=structuredClone(fixtureGolden.twitch);response.data[0].created_at='2026-11-30T16:00:00Z';
  await expect(twitchPage(lease(),{...deps,request:async()=>response})).rejects.toThrow('invalid_response');
});
test('Twitch window alignment matches local minute coverage contract',async()=>{
  const {deps}=fixtureDeps();await expect(twitchPage({...lease(),window_start:'2026-11-29T15:00:01Z'},{...deps,request:async()=>fixtureGolden.twitch})).rejects.toThrow('invalid_window');
});
