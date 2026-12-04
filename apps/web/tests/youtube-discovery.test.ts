import {afterEach,describe,expect,it,vi} from 'vitest';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {videoSchema,videoPageSchema,integrationPageSchema} from '../features/discover/schemas';
import {VideoDetails} from '../features/discover/videos';
import {getVideos} from '../features/discover/api';
import {IntegrationControls} from '../features/integrations/controls';
import {settingsSchema} from '../features/discover/schemas';

afterEach(()=>vi.unstubAllGlobals());
const video={id:'fixture-video',content_id:'fixture-video',account_id:'fixture-account',provider_content_id:'VideoFixture',url:'https://www.youtube.com/watch?v=VideoFixture',title:'Fixture whole video',published_at:null,duration_seconds:null,discovered_at:'2026-11-29T16:00:00Z',discovery_date:'2026-11-30',discovery_time:'000000',reported_live_state:null,actual_start:null,actual_end:null,privacy_status:null,upload_status:null,availability:'unknown',content_type:'UNKNOWN',highlight_state:'not-selected',fixture:true,provenance:'fixture',source_ids:['fixture-source'],source_labels:['Shared fixture channel']};

describe('YouTube video metadata without invented highlights or analytics',()=>{
  it('retains nullable reported fields and keeps whole video unselected',()=>{
    const value=videoSchema.parse(video);
    expect(value.published_at).toBeNull();
    expect(value.duration_seconds).toBeNull();
    expect(value.content_type).toBe('UNKNOWN');
    expect(value.highlight_state).toBe('not-selected');
    expect(videoPageSchema.parse({items:[],total:0,next_cursor:null}).total).toBe(0);
    expect(()=>videoSchema.parse({...video,score:95})).toThrow();
    expect(()=>videoSchema.parse({...video,view_count:100000})).toThrow();
    expect(()=>videoSchema.parse({...video,highlight_state:'approved'})).toThrow();
  });
  it('renders actual source attribution, unknowns and selection action with no score/download',()=>{
    const html=renderToStaticMarkup(createElement(VideoDetails,{video:videoSchema.parse(video),onSelect:()=>{}}));
    expect(html).toContain('Fixture data');
    expect(html).toContain('Shared fixture channel');
    expect(html).toContain('Whole video');
    expect(html).toContain('Unknown');
    expect(html).toContain('Select timestamps');
    expect(html).toContain('Original source');
    expect(html).not.toContain('Score');
    expect(html).not.toContain('Download');
    expect(html).not.toContain('Render');
    expect(html).not.toContain('Approved');
  });
  it('queries only chronological video filters and stable page cursor',async()=>{
    let requested='';
    vi.stubGlobal('fetch',async(input:unknown)=>{
      requested=String(input);return new Response(JSON.stringify({items:[video],total:1,next_cursor:null}),{status:200});
    });
    await getVideos({source_id:'dynamic-source',creator_id:'dynamic-creator'},'cursor/+');
    const url=new URL(requested);
    expect(url.searchParams.get('source_id')).toBe('dynamic-source');
    expect(url.searchParams.get('creator_id')).toBe('dynamic-creator');
    expect(url.searchParams.get('cursor')).toBe('cursor/+');
    expect(url.searchParams.has('sort')).toBe(false);
    expect(url.searchParams.has('min_score')).toBe(false);
  });
  it('keeps provider gates separate when Twitch is unavailable and YouTube is fixture-ready',()=>{
    const settings=settingsSchema.parse({revision:1,paused:true,live_enabled:false,fixture_mode:true,gate_reasons:['twitch_missing']});
    const integrations=integrationPageSchema.parse({items:[{namespace:'twitch',capability:'metadata-discovery',credentials_present:false,status:'blocked',source_bindings:[],gate_reasons:['twitch_missing']},{namespace:'youtube',capability:'metadata-discovery',credentials_present:false,status:'fixture-ready',fixture_mode:true,source_bindings:[],gate_reasons:[]}]}).items;
    const html=renderToStaticMarkup(createElement(IntegrationControls,{settings,integrations,sources:[],busy:false,preview:null,onPause:()=>{},onPreview:()=>{},onConfirm:()=>{},onDismiss:()=>{}}));
    expect(html).toContain('fixture-ready');
    expect(html).toContain('twitch_missing');
    expect(html).not.toContain('Credentials stored locally');
    expect(html).not.toContain('type="password"');
  });
});
