import { expect, test } from 'vitest';
import { runScheduled } from '../src/scheduler';
import worker from '../src/index';
import { Budget } from '../src/limits';
import { fixtureDeps, fixtureGolden, lease, NOW } from './helpers';

test('default Worker is disabled and exposes no mutating HTTP endpoint', async()=>{
  const result=await worker.scheduled({scheduledTime:Date.parse(NOW)},{});
  expect(result.status).toBe('disabled'); expect((await worker.fetch(new Request('https://worker.invalid/claim'),{})).status).toBe(404);
});
test('disabled scheduler makes no network or RPC request',async()=>{
  const {deps,rpc,urls}=fixtureDeps(); deps.enabled=false;
  expect((await runScheduled(deps,NOW)).status).toBe('disabled'); expect(rpc.calls).toEqual([]);expect(urls).toEqual([]);
});
test('one broken account does not prevent another permitted account',async()=>{
  const {deps,rpc}=fixtureDeps([lease(1),lease(2)]);let calls=0;
  deps.fetch=async()=>{if(++calls===1)return new Response('',{status:503});return Response.json(fixtureGolden.twitch);};
  const result=await runScheduled(deps,NOW);
  expect(rpc.failures[0].code).toBe('provider_unavailable'); expect(rpc.commits).toHaveLength(1); expect(result.status).toBe('partial');
});
test('resume uses committed provider cursor and never creates a false complete run',async()=>{
  const {deps,rpc,urls}=fixtureDeps([{...lease(),provider_cursor:'saved-cursor'}]);
  await runScheduled(deps,NOW);
  expect(urls[0]).toContain('after=saved-cursor');
  expect((rpc.commits[0].page as {complete:boolean}).complete).toBe(false);
  expect((rpc.commits[0].page as {next_cursor:string}).next_cursor).toBe('cursor-two');
});
test('durable exhausted item is not sent again after next cron',async()=>{
  const account=lease(); const {deps,rpc,urls}=fixtureDeps([account]); rpc.attempts.set(account.work_id,5);
  await runScheduled(deps,NOW);
  expect(urls).toEqual([]); expect(rpc.failures[0].permanent).toBe(true); expect(rpc.failures[0].code).toBe('attempts_exhausted');
});
test('Retry-After overrides exponential retry and status stays partial',async()=>{
  const {deps,rpc}=fixtureDeps(); deps.fetch=async()=>new Response('',{status:429,headers:{'Retry-After':'120'}});
  const result=await runScheduled(deps,NOW);
  expect(result.status).toBe('partial'); expect(rpc.failures[0].retry_at).toBe('2026-11-29T16:02:00.000Z');
});
test('missing or expired session blocks without contacting provider',async()=>{
  for(const mode of ['missing','expired']){
    const {deps,rpc,sessions,urls}=fixtureDeps();if(mode==='missing')sessions.missing=true;else sessions.expires=NOW;
    await runScheduled(deps,NOW); expect(urls).toEqual([]);expect(rpc.failures[0].code).toBe('credentials_unavailable');
  }
});
test('session rotation during provider call prevents stale commit',async()=>{
  const {deps,rpc,sessions}=fixtureDeps();deps.fetch=async()=>{sessions.generation='rotated';return Response.json(fixtureGolden.twitch);};
  await runScheduled(deps,NOW);expect(rpc.commits).toEqual([]);expect(rpc.failures[0].code).toBe('credentials_changed');
});
test('stale server commit is rejected and reported rather than counted as discovery',async()=>{
  const {deps,rpc}=fixtureDeps();rpc.staleCommit=true;
  const result=await runScheduled(deps,NOW);expect(result.discovered).toBe(0);expect(result.status).toBe('partial');
});
test('database outage returns offline without provider traffic',async()=>{
  const {deps,rpc,urls}=fixtureDeps();rpc.down=true;
  expect((await runScheduled(deps,NOW)).status).toBe('offline');expect(urls).toEqual([]);
});
test('80 percent usage skips optional backfill without charging a provider request',async()=>{
  const {deps,rpc,urls}=fixtureDeps([{...lease(),scan_mode:'backfill'}]);rpc.budget.database_bytes=320000000;
  await runScheduled(deps,NOW); expect(urls).toEqual([]); expect(rpc.failures[0].code).toBe('budget_yield');
});

test('global RPC operation IDs cannot collide across reserve and attempted receipt',async()=>{
  const {deps,rpc}=fixtureDeps();const original=rpc.call.bind(rpc);const ids=new Map<string,string>();
  rpc.call=async(name,payload)=>{
    if(typeof payload.operation_id==='string'){
      const previous=ids.get(payload.operation_id);if(previous&&previous!==name)throw new Error('strict RPC idempotency conflict');ids.set(payload.operation_id,name);
    }
    return original(name,payload);
  };
  const result=await runScheduled(deps,NOW);expect(result.discovered).toBe(1);expect(rpc.commits).toHaveLength(1);
});
test('separate durable attempts charge separate quota reservations',async()=>{
  const account=lease();const {deps,rpc}=fixtureDeps([account]);deps.fetch=async()=>new Response('',{status:503});
  await runScheduled(deps,NOW);rpc.queue.push({...account,fence:2});await runScheduled({...deps,budget:new Budget()},'2026-11-29T16:01:00.000Z');
  const reserves=rpc.calls.filter(call=>call.name==='reserve_quota');expect(reserves).toHaveLength(2);expect(reserves[0].payload.operation_id).not.toBe(reserves[1].payload.operation_id);
});
test('one 401 renewal and one replay remain quota charged and bounded',async()=>{
  const {deps,rpc,sessions}=fixtureDeps();let providerCalls=0;let authCalls=0;
  deps.fetch=async input=>{
    if(String(input).includes('/oauth2/token')){authCalls++;return Response.json({access_token:'SYNTHETIC-ROTATED'});}
    return ++providerCalls===1?new Response('',{status:401}):Response.json(fixtureGolden.twitch);
  };
  sessions.renew=async(_namespace,_project,authRequest)=>{await authRequest(new URLSearchParams({grant_type:'client_credentials',client_id:'fixture-client',client_secret:'SYNTHETIC-SECRET'}));sessions.generation='new-generation';return true;};
  const result=await runScheduled(deps,NOW);
  expect(result.discovered).toBe(1);expect(providerCalls).toBe(2);expect(authCalls).toBe(1);expect(rpc.calls.filter(call=>call.name==='record_attempt')).toHaveLength(2);expect(result.requests).toBeLessThanOrEqual(20);
});
test('provider forbidden response ends item without automatic retry',async()=>{
  const {deps,rpc}=fixtureDeps();deps.fetch=async()=>new Response('',{status:403});await runScheduled(deps,NOW);
  expect(rpc.failures[0].code).toBe('permission_denied');expect(rpc.failures[0].permanent).toBe(true);
});
test('successful Twitch rate headers pause other accounts sharing the credential project',async()=>{
  const {deps,rpc}=fixtureDeps([lease(1),lease(2)]);let sends=0;
  deps.fetch=async()=>{sends++;return Response.json(fixtureGolden.twitch,{headers:{'Ratelimit-Remaining':'0','Ratelimit-Reset':'1795968120'}});};
  await runScheduled(deps,NOW);expect(sends).toBe(1);expect(rpc.commits).toHaveLength(1);expect(rpc.commits[0].rate_limit).toEqual({remaining:0,reset_at:'2026-11-29T16:02:00.000Z'});
});
test('session clear during commit acknowledgement is reported and never counted successful',async()=>{
  const {deps,rpc,sessions}=fixtureDeps();const original=rpc.call.bind(rpc);
  rpc.call=async(name,payload)=>{const result=await original(name,payload);if(name==='commit_discovery')sessions.missing=true;return result;};
  const result=await runScheduled(deps,NOW);expect(result.discovered).toBe(0);expect(result.errors).toContain('credentials_changed');
});
test('duplicate Cron does not send provider request twice for an already claimed invocation',async()=>{
  const {deps,rpc,urls}=fixtureDeps();await runScheduled(deps,NOW);const sent=urls.length;
  await runScheduled({...deps,budget:new Budget()},NOW);expect(urls).toHaveLength(sent);expect(rpc.commits).toHaveLength(1);
});
test('unknown RPC fields cannot be silently treated as a successful claim',async()=>{
  const {deps,rpc,urls}=fixtureDeps();const original=rpc.call.bind(rpc);
  rpc.call=async(name,payload)=>{const value=await original(name,payload);return name==='claim_due'?{...value as object,access_token:'SYNTHETIC_UNEXPECTED'}:value;};
  const result=await runScheduled(deps,NOW);expect(urls).toEqual([]);expect(result.errors).toContain('invalid_response');
});
