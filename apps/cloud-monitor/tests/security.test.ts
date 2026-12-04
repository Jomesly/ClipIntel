import { expect, test, vi } from 'vitest';
import { boundedJson, fetchJson, FixedRpcClient } from '../src/rpc';
import { runScheduled } from '../src/scheduler';
import { Budget } from '../src/limits';
import { fixtureDeps, lease, NOW } from './helpers';

test('fixture runner cannot be pointed at real provider endpoints',async()=>{
  const {deps,rpc,urls}=fixtureDeps();deps.origins={twitch:'https://api.twitch.tv',youtube:'https://www.googleapis.com'};
  const result=await runScheduled(deps,NOW);expect(result.status).toBe('blocked');expect(rpc.calls).toEqual([]);expect(urls).toEqual([]);
});
test('live execution is disabled even when caller supplies enabling booleans',async()=>{
  const {deps,rpc,urls}=fixtureDeps();deps.fixture=false;
  expect((await runScheduled(deps,NOW)).status).toBe('blocked');expect(rpc.calls).toEqual([]);expect(urls).toEqual([]);
});
test('redirect is never followed and provider error bodies are not exposed',async()=>{
  const {deps,rpc}=fixtureDeps();deps.fetch=async()=>new Response('SENSITIVE_SENTINEL',{status:302,headers:{Location:'http://127.0.0.1/private'}});
  const result=await runScheduled(deps,NOW);expect(JSON.stringify(result)).not.toContain('SENSITIVE_SENTINEL');expect(rpc.failures[0].code).toBe('redirect_forbidden');
});
test('streamed decompressed byte cap rejects before JSON parsing',async()=>{
  const stream=new ReadableStream<Uint8Array>({start(controller){controller.enqueue(new Uint8Array(262145));controller.close();}});
  await expect(boundedJson(new Response(stream))).rejects.toThrow('response_too_large');
});
test('malformed JSON never echoes payload into diagnostics',async()=>{
  await expect(boundedJson(new Response('SENSITIVE_SENTINEL'))).rejects.toThrow('invalid_response');
});
test('RPC fixture origin rejects localhost, credentials, arbitrary host, paths and redirects',async()=>{
  for(const origin of ['http://localhost:3000','https://127.0.0.1','https://x.invalid/path','https://u:p@x.invalid','https://real.supabase.co']) {
    expect(()=>new FixedRpcClient({origin,fixture:true,fetch:async()=>Response.json({}),credentials:()=>({token:'SYNTHETIC',generation:'1'})})).toThrow();
  }
});
test('RPC admits enumerated RPC names and keeps credentials in headers only',async()=>{
  const seen:Array<{url:string;init?:RequestInit}>=[];
  const rpc=new FixedRpcClient({origin:'https://database.invalid',fixture:true,credentials:()=>({token:'SYNTHETIC',generation:'1'}),fetch:async(url,init)=>{seen.push({url:String(url),init});return Response.json({accepted:true});}});
  await expect(rpc.call('operator_create_binding',{})).rejects.toThrow('rpc_forbidden');
  await rpc.call('read_health',{});
  expect(seen).toHaveLength(1);expect(seen[0].url).toBe('https://database.invalid/rest/v1/rpc/read_health');expect(seen[0].url).not.toContain('SYNTHETIC');expect(String(seen[0].init?.body)).toBe('{"request":{}}');
  expect(new Headers(seen[0].init?.headers).get('Authorization')).toBe('Bearer SYNTHETIC');
});
test('decoded byte accounting includes whitespace before JSON normalization',async()=>{
  let bytes=0;await boundedJson(new Response('   {"ok":true}   '),262144,count=>{bytes+=count;});expect(bytes).toBe(17);
});
test('nonresponsive transport respects total deadline without returning a false success',async()=>{
  vi.useFakeTimers();try{
    const pending=fetchJson(async()=>new Promise<Response>(()=>{}),'https://provider.invalid',{},Date.parse(NOW)+30000,()=>new Date(NOW));
    const assertion=expect(pending).rejects.toThrow('request_timeout');await vi.advanceTimersByTimeAsync(30000);await assertion;
  }finally{vi.useRealTimers();}
});
test('RPC records exact decoded bytes rather than normalized JSON size',async()=>{
  const rpc=new FixedRpcClient({origin:'https://database.invalid',fixture:true,credentials:()=>({token:'SYNTHETIC',generation:'1'}),fetch:async()=>new Response('   {"accepted":true}   ')});
  await rpc.call('read_health',{});expect(rpc.bytesRead).toBe(23);
});
test('live RPC transport cannot send outside approved activation despite a valid hostname',async()=>{
  let sent=0;const rpc=new FixedRpcClient({origin:'https://synthetic.supabase.co',fixture:false,credentials:()=>({token:'SYNTHETIC',generation:'1'}),fetch:async()=>{sent++;return Response.json({});}});
  await expect(rpc.call('read_health',{})).rejects.toThrow('live_cloud_activation_not_approved');expect(sent).toBe(0);
});
