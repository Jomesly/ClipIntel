import {afterEach,describe,expect,it,vi} from 'vitest';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {manualSchema,manualPageSchema,parseManualBounds,safeManualUrl} from '../features/discover/schemas';
import {ManualDetails} from '../features/discover/manual';
import {createManualLink,addManualSegment,updateManualLink} from '../features/discover/api';

afterEach(()=>vi.unstubAllGlobals());
const record={id:'fixture-link',platform_id:null,source_id:null,url:'https://youtu.be/VideoFixture?t=30',canonical_identity:'youtube:VideoFixture',title:'Human annotation',notes:'<script>untrusted()</script>',creator_ids:[],group_ids:[],discovered_at:'2026-11-29T15:59:59.000000+00:00',discovery_date:'2026-11-29',discovery_time:'235959',priority:'normal',acquisition_status:'UNKNOWN',usage_status:'UNKNOWN',origin:'fixture',fixture:true,revision:1,selection_state:'start-only',segments:[{id:'fixture-segment',link_id:'fixture-link',start_ms:30000,end_ms:null,selection_method:'user-url',origin:'fixture',revision:1,created_at:'2026-11-29T15:59:59.000000+00:00',selection_state:'start-only'}]};

describe('manual links and timestamp contracts',()=>{
  it('retains fixture origin, unknown rights and start-only selections independently',()=>{
    const value=manualSchema.parse(record);
    expect(value.origin).toBe('fixture');
    expect(value.acquisition_status).toBe('UNKNOWN');
    expect(value.segments[0].end_ms).toBeNull();
    expect(value.selection_state).toBe('start-only');
    expect(manualPageSchema.parse({items:[],total:0,next_cursor:null}).items).toEqual([]);
    expect(()=>manualSchema.parse({...record,origin:'user'})).toThrow();
    expect(()=>manualSchema.parse({...record,provider_title:'Provider copy'})).toThrow();
  });
  it('converts exact human seconds to integer milliseconds and preserves zero',()=>{
    expect(parseManualBounds('','')).toEqual({});
    expect(parseManualBounds('0','')).toEqual({start_ms:0});
    expect(parseManualBounds('0','30')).toEqual({start_ms:0,end_ms:30000});
    expect(parseManualBounds('1.001','2.125')).toEqual({start_ms:1001,end_ms:2125});
  });
  it.each([['','30'],['-1',''],['NaN',''],['Infinity',''],['1e3',''],['1.0001',''],['2','2'],['30','2'],['9007199254741','']])('rejects ambiguous or unsafe seconds %s %s',(start,end)=>{
    expect(()=>parseManualBounds(start,end)).toThrow();
  });
  it('allows only public original links and approved video timestamp parameters',()=>{
    expect(safeManualUrl(record.url)).toBe(record.url);
    expect(safeManualUrl('https://www.youtube.com/watch?v=VideoFixture')).toBe('https://www.youtube.com/watch?v=VideoFixture');
    for(const url of ['javascript:alert(1)','https://example.com/?key=secret','https://www.youtube.com/watch?v=x&key=secret','https://www.youtube.com/watch?v=x#secret','https://user:secret@example.com/','https://127.0.0.1/a']){
      expect(safeManualUrl(url)).toBeNull();
    }
  });
  it('shows human provenance, original link and unknown rights without executable annotations',()=>{
    const html=renderToStaticMarkup(createElement(ManualDetails,{record:manualSchema.parse(record)}));
    expect(html).toContain('Fixture data');
    expect(html).toContain('Human annotation');
    expect(html).toContain('Start-only bookmark');
    expect(html).toContain('UNKNOWN');
    expect(html).toContain('Original source');
    expect(html).toContain('noopener noreferrer');
    expect(html).toContain('&lt;script&gt;');
    expect(html).not.toContain('<script>');
    expect(html).not.toContain('Download');
    expect(html).not.toContain('Render');
  });
});

describe('manual mutation requests',()=>{
  it('carries stable idempotency keys and revision envelopes without author flags',async()=>{
    const calls:{path:string;headers:Headers;payload:Record<string,unknown>}[]=[];
    vi.stubGlobal('fetch',async(input:unknown,init?:RequestInit)=>{
      calls.push({path:String(input),headers:new Headers(init?.headers),payload:JSON.parse(String(init?.body))});
      return new Response(JSON.stringify(record),{status:201});
    });
    await createManualLink({url:'https://youtu.be/VideoFixture',start_ms:0},'stable-create');
    await addManualSegment('fixture-link',{expected_link_revision:1,start_ms:0,end_ms:30000},'stable-segment');
    await updateManualLink('fixture-link',{notes:'User edit'},1);
    expect(calls[0].path).toContain('/discovery/manual/links');
    expect(calls[0].headers.get('Idempotency-Key')).toBe('stable-create');
    expect(calls[0].payload).toEqual({url:'https://youtu.be/VideoFixture',start_ms:0});
    expect(calls[1].path).toContain('/fixture-link/segments');
    expect(calls[1].headers.get('Idempotency-Key')).toBe('stable-segment');
    expect(calls[1].payload).toEqual({expected_link_revision:1,start_ms:0,end_ms:30000});
    expect(calls[2].payload).toEqual({expected_revision:1,patch:{notes:'User edit'}});
  });
});
