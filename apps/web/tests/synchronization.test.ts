import {afterEach,describe,expect,it,vi} from 'vitest';
import {createElement} from 'react';
import {renderToStaticMarkup} from 'react-dom/server';
import {clearSession,session} from '../features/creators/api';
import {getSynchronizationStatus,refreshSynchronization,setSynchronizationPaused} from '../features/discover/api';
import {synchronizationStatusSchema} from '../features/discover/schemas';
import {SynchronizationStatus} from '../features/discover/synchronization-section';

const disabled={state:'disabled',fixture:false,revision:1,last_success:null,last_error:null,
  pending_ack:0,pending_config:0,live_enabled:false,
  gate_reasons:['cloud_activation_not_approved','session_only_remote_credentials']};
afterEach(()=>{clearSession();vi.unstubAllGlobals();});

describe('synchronization trust and presentation',()=>{
  it('rejects malformed counters, unsupported states and credential-bearing response fields',()=>{
    expect(synchronizationStatusSchema.parse(disabled).last_success).toBeNull();
    for(const change of [{pending_ack:-1},{pending_config:1.5},{revision:0},{state:'everything-ready'},
      {live_enabled:true},{access_token:'SYNTHETIC-SECRET'},{last_success:'not-a-date'}]){
      expect(()=>synchronizationStatusSchema.parse({...disabled,...change})).toThrow();
    }
  });
  it('shows disabled monitoring and unknown observations without implying overnight success',()=>{
    const html=renderToStaticMarkup(createElement(SynchronizationStatus,{status:synchronizationStatusSchema.parse(disabled),busy:false,onReload:()=>{},onRefresh:()=>{},onPause:()=>{}}));
    expect(html).toContain('Cloud synchronization');
    expect(html).toContain('Disabled');
    expect(html).toContain('Unknown');
    expect(html).toContain('session only');
    expect(html).toContain('Live overnight monitoring has not been verified');
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*>Sync metadata now/);
    expect(html).not.toContain('type="password"');
    expect(html).not.toContain('Deploy');
  });
  it('keeps partial fixture coverage, pending counts and original Manila observations visible',()=>{
    const status=synchronizationStatusSchema.parse({...disabled,state:'partial',fixture:true,pending_ack:3,pending_config:2,
      last_success:'2026-11-29T16:00:00Z',cloud_last_success:null,coverage:'Partial: synthetic retained range gap'});
    const html=renderToStaticMarkup(createElement(SynchronizationStatus,{status,busy:false,onReload:()=>{},onRefresh:()=>{},onPause:()=>{}}));
    expect(html).toContain('Fixture data');
    expect(html).toContain('Partial: synthetic retained range gap');
    expect(html).toContain('30 Nov 2026');
    expect(html).toContain('Pending acknowledgements');
    expect(html).toContain('>3<');
    expect(html).toContain('>2<');
    expect(html).not.toMatch(/<button[^>]*disabled=""[^>]*>Sync metadata now/);
  });
  it('makes a local pause distinct from verified remote revocation',()=>{
    const status=synchronizationStatusSchema.parse({...disabled,state:'paused',fixture:true,revision:3});
    const html=renderToStaticMarkup(createElement(SynchronizationStatus,{status,busy:false,onReload:()=>{},onRefresh:()=>{},onPause:()=>{}}));
    expect(html).toContain('Paused locally');
    expect(html).toContain('Remote pause is pending until acknowledged');
    expect(html).toContain('Resume synchronization');
  });
  it('exposes a scoped recovery action and stale warning when its own request fails',()=>{
    const html=renderToStaticMarkup(createElement(SynchronizationStatus,{status:null,error:'Local service unavailable.',busy:false,onReload:()=>{},onRefresh:()=>{},onPause:()=>{}}));
    expect(html).toContain('role="alert"');
    expect(html).toContain('Reload sync status');
    expect(html).toContain('Local service unavailable.');
    expect(html).toContain('Sync status is unknown');
  });
});

describe('authenticated synchronization controls',()=>{
  it('uses local session CSRF and a revision-checked pause body with no secret or enrollment input',async()=>{
    const calls:{url:string;init?:RequestInit}[]=[];
    vi.stubGlobal('fetch',async(input:unknown,init?:RequestInit)=>{
      calls.push({url:String(input),init});
      return new Response(JSON.stringify(calls.length===1?{csrf_token:'fixture-csrf'}:{...disabled,state:'paused',revision:4}));
    });
    await session('fixture-bootstrap');
    const result=await setSynchronizationPaused(true,3);
    expect(result.revision).toBe(4);
    expect(calls[1].url).toBe('http://127.0.0.1:8765/api/v1/synchronization/pause');
    expect(calls[1].init?.method).toBe('POST');
    expect(calls[1].init?.headers).toMatchObject({'X-CSRF-Token':'fixture-csrf','Content-Type':'application/json'});
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({paused:true,expected_revision:3});
  });
  it('loads status and submits bounded refresh through the existing private local request helper',async()=>{
    const calls:{url:string;init?:RequestInit}[]=[];
    vi.stubGlobal('fetch',async(input:unknown,init?:RequestInit)=>{
      calls.push({url:String(input),init});return new Response(JSON.stringify(disabled));
    });
    expect((await getSynchronizationStatus()).state).toBe('disabled');
    expect((await refreshSynchronization()).live_enabled).toBe(false);
    expect(calls.map(call=>call.url)).toEqual(['http://127.0.0.1:8765/api/v1/synchronization/status','http://127.0.0.1:8765/api/v1/synchronization/refresh']);
    expect(calls[0].init?.credentials).toBe('include');
    expect(JSON.parse(String(calls[1].init?.body))).toEqual({});
  });
});
