import {afterEach,describe,expect,it,vi} from 'vitest';
import {
  candidatePageSchema,candidateSchema,integrationPageSchema,settingsSchema,
  bindingPreviewSchema,discoveryStatus,formatKnown,formatManila,rankingSummary,safeOriginalUrl,
} from '../features/discover/schemas';
import {buildCandidateQuery,emptyFilters} from '../features/discover/filters';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {CandidateDetails} from '../features/discover/details';
import {IntegrationControls} from '../features/integrations/controls';
import {setMonitoringPaused} from '../features/discover/api';

afterEach(()=>vi.unstubAllGlobals());

const candidate={id:'fixture-candidate',content_id:'fixture-content',title:'Fixture clip',
  url:'https://clips.twitch.tv/FixtureClip',provider_content_id:'FixtureClip',account_id:'fixture-account',
  source_ids:['fixture-source'],source_labels:['Fixture shared account'],created_at:null,
  discovered_at:'2026-11-29T16:00:00Z',discovery_date:'2026-11-30',duration:30,vod_id:null,
  vod_offset:0,view_count:null,score:null,coverage:0,ranking:null,
  states:{discovery:'discovered',acquisition:'link-only',screening:'not_evaluated'},fixture:true};

describe('discovery response contracts',()=>{
  it('preserves unknown metadata and known zero without inventing a score or VOD offset',()=>{
    const value=candidateSchema.parse(candidate);
    expect(value.vod_offset).toBe(0);
    expect(value.view_count).toBeNull();
    expect(value.created_at).toBeNull();
    expect(value.score).toBeNull();
    expect(value.fixture).toBe(true);
    expect(formatKnown(value.vod_offset,' s')).toBe('0 s');
    expect(formatKnown(value.view_count)).toBe('Unknown');
  });
  it('accepts a successful empty page and rejects a missing or negative count',()=>{
    expect(candidatePageSchema.parse({items:[],total:0,next_cursor:null}).total).toBe(0);
    expect(()=>candidatePageSchema.parse({items:[],next_cursor:null})).toThrow();
    expect(()=>candidatePageSchema.parse({items:[],total:-1,next_cursor:null})).toThrow();
  });
  it('never treats incomplete evidence as internal or organizer approval',()=>{
    expect(rankingSummary(candidateSchema.parse(candidate))).toBe('Unknown score · 0% evidence coverage');
    const ranked=candidateSchema.parse({...candidate,score:95,coverage:0.2});
    expect(rankingSummary(ranked)).toBe('95.0 provisional · 20% evidence coverage');
    expect(ranked.states.acquisition).toBe('link-only');
    expect(()=>candidateSchema.parse({...candidate,score:101})).toThrow();
  });
  it('renders original discovery in Asia/Manila and preserves unknown dates',()=>{
    expect(formatManila('2026-11-29T16:00:00Z')).toContain('30 Nov 2026');
    expect(formatManila(null)).toBe('Unknown');
    expect(formatManila('invalid')).toBe('Unknown');
  });
  it('rejects unsafe original links and never follows a credential-bearing URL',()=>{
    expect(safeOriginalUrl(candidate.url)).toBe(candidate.url);
    for(const url of ['javascript:alert(1)','https://example.com/?token=secret','https://user:secret@example.com/','http://127.0.0.1/','https://clips.twitch.tv/Fixture#access_token=secret']){
      expect(safeOriginalUrl(url)).toBeNull();
    }
  });
  it('keeps credential and policy blockers visible without a fabricated running state',()=>{
    const settings=settingsSchema.parse({revision:1,paused:false,live_enabled:false,gate_reasons:['Credentials missing','Retention authorization required']});
    expect(discoveryStatus(settings)).toBe('Live discovery blocked');
    expect(discoveryStatus({...settings,paused:true})).toBe('Monitoring paused');
    const integrations=integrationPageSchema.parse({items:[{namespace:'fixture-provider',capability:'metadata-discovery',credentials_present:false,status:'credentials_missing',source_bindings:[]}]});
    expect(integrations.items[0].namespace).toBe('fixture-provider');
    expect(integrations.items[0].credentials_present).toBe(false);
  });
  it('requires a digest and source revision for identity confirmation',()=>{
    const preview=bindingPreviewSchema.parse({preview_id:'fixture-preview',digest:'fixture-digest',source_id:'fixture-source',source_revision:2,account:{provider_account_id:'1234',login:'fixture',display_name:'Fixture'},expires_at:'2026-11-29T12:05:00Z'});
    expect(preview.source_revision).toBe(2);
    expect(()=>bindingPreviewSchema.parse({...preview,digest:''})).toThrow();
  });
});

describe('discovery filters',()=>{
  it('encodes dynamic identifiers, source text and dates without adding campaign or media actions',()=>{
    const params=buildCandidateQuery({...emptyFilters,query:'a & b',creator_id:'creator-id',source_id:'source-id',discovery_date:'2026-11-30',sort:'score'},'cursor/+');
    expect(params.get('query')).toBe('a & b');
    expect(params.get('creator_id')).toBe('creator-id');
    expect(params.get('source_id')).toBe('source-id');
    expect(params.get('discovery_date')).toBe('2026-11-30');
    expect(params.get('cursor')).toBe('cursor/+');
    expect(params.has('campaign_id')).toBe(false);
    expect(params.get('limit')).toBe('50');
  });
  it('omits empty fields, retains zero duration and rejects invalid date/range',()=>{
    const params=buildCandidateQuery({...emptyFilters,min_duration:'0',max_duration:'60'});
    expect(params.has('creator_id')).toBe(false);
    expect(params.get('min_duration')).toBe('0');
    expect(()=>buildCandidateQuery({...emptyFilters,discovery_date:'2026-02-31'})).toThrow();
    expect(()=>buildCandidateQuery({...emptyFilters,min_duration:'70',max_duration:'60'})).toThrow();
  });
});

describe('discovery presentation',()=>{
  it('labels fixture data, unknown fields and independent lifecycle states',()=>{
    const html=renderToStaticMarkup(createElement(CandidateDetails,{candidate:candidateSchema.parse(candidate)}));
    expect(html).toContain('Fixture data');
    expect(html).toContain('Unknown score');
    expect(html).toContain('VOD offset');
    expect(html).toContain('0 s');
    expect(html).toContain('Original source');
    expect(html).toContain('noopener noreferrer');
    expect(html).toContain('link-only');
    expect(html).not.toContain('Download');
    expect(html).not.toContain('Render');
    expect(html).not.toContain('Organizer approved');
  });
  it('shows missing credentials and policy blockers alongside a disabled account lookup',()=>{
    const settings=settingsSchema.parse({revision:1,paused:false,live_enabled:false,gate_reasons:['Retention authorization required']});
    const integrations=integrationPageSchema.parse({items:[{namespace:'fixture-provider',display_name:'Fixture provider',capability:'metadata-discovery',credentials_present:false,status:'credentials_missing',source_bindings:[]}]}).items;
    const html=renderToStaticMarkup(createElement(IntegrationControls,{settings,integrations,sources:[],busy:false,onPause:()=>{},onPreview:()=>{},onConfirm:()=>{},onDismiss:()=>{},preview:null}));
    expect(html).toContain('Credentials missing');
    expect(html).toContain('Retention authorization required');
    expect(html).toContain('Fixture provider');
    expect(html).toContain('No source accounts configured');
    expect(html).not.toContain('type="password"');
  });
});

describe('discovery control requests',()=>{
  it('sends settings through the expected revision and patch envelope',async()=>{
    let payload:unknown;
    vi.stubGlobal('fetch',async(_input:unknown,init?:RequestInit)=>{
      payload=JSON.parse(String(init?.body));
      return new Response(JSON.stringify({revision:3,paused:true,live_enabled:false,gate_reasons:[]}),{status:200});
    });
    const result=await setMonitoringPaused(true,2);
    expect(payload).toEqual({expected_revision:2,patch:{paused:true}});
    expect(result.revision).toBe(3);
  });
});
