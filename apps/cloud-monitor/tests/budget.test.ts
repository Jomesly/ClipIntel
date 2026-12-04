import { describe, expect, test } from 'vitest';
import { Budget, capacityState } from '../src/limits';
import { runScheduled } from '../src/scheduler';
import { capacity, fixtureDeps, lease, NOW } from './helpers';

describe('whole-work-unit resource admission', () => {
  test('held completion slots cannot be spent by another work unit', () => {
    const budget = new Budget(20); const first = budget.reserve(6)!;
    expect(budget.reserve(15)).toBeUndefined();
    first.use(); first.release();
    const second = budget.reserve(19)!;
    for (let i=0;i<19;i++) second.use();
    expect(budget.used).toBe(20); expect(() => second.use()).toThrow();
  });
  test('one request left yields without claiming or contacting provider', async () => {
    const {deps,rpc,urls} = fixtureDeps();
    const spent = deps.budget.reserve(19)!; for(let i=0;i<19;i++) spent.use(); spent.release();
    await runScheduled(deps,NOW);
    expect(urls).toEqual([]); expect(rpc.calls.filter(c=>c.name==='claim_due')).toHaveLength(0);
    expect(deps.budget.used).toBeLessThanOrEqual(20);
  });
  test('bounded run handles many due accounts without crossing request cap', async () => {
    const {deps,rpc,urls} = fixtureDeps(Array.from({length:100},(_,i)=>lease(i+1)));
    const result = await runScheduled(deps,NOW);
    expect(result.accounts).toBeGreaterThan(0); expect(result.accounts).toBeLessThanOrEqual(4);
    expect(urls.length).toBeLessThanOrEqual(result.accounts*2);
    expect(deps.budget.used).toBe(rpc.calls.length+urls.length);
    expect(deps.budget.used).toBeLessThanOrEqual(20);
  });
  test.each([[.69,'normal'],[.7,'warning'],[.8,'throttled'],[.9,'stopped']])('quota ratio %s gives %s',(ratio,want)=> {
    expect(capacityState(capacity({database_bytes:Number(ratio)*400000000}),new Date(NOW))).toBe(want);
  });
  test.each([{}, {observed_at:'2026-11-29T14:59:59Z'}, {database_limit_bytes:0}])('unknown or stale allocation stops intake %j', async bad => {
    const {deps,rpc,urls}=fixtureDeps(); rpc.budget=bad as unknown as typeof rpc.budget;
    const result=await runScheduled(deps,NOW);
    expect(result.status).toBe('blocked'); expect(urls).toEqual([]);
  });
  test('90 percent growth stops intake without cleanup or paid fallback', async () => {
    const {deps,rpc,urls}=fixtureDeps(); rpc.budget=capacity({egress_bytes:3600000000});
    const result=await runScheduled(deps,NOW);
    expect(result.status).toBe('quota'); expect(urls).toEqual([]); expect(rpc.commits).toEqual([]);
  });
  test('RPC response bytes count toward invocation egress and never bypass page cap',async()=>{
    const {deps,rpc}=fixtureDeps();await runScheduled(deps,NOW);
    expect(deps.budget.bytes).toBeGreaterThan(1500);
    const other=fixtureDeps();const original=other.rpc.call.bind(other.rpc);other.rpc.call=async(name,payload)=>{const value=await original(name,payload);return name==='read_health'?{...value as object,padding:'x'.repeat(262144)}:value;};
    expect((await runScheduled(other.deps,NOW)).status).toBe('offline');expect(other.urls).toEqual([]);
  });
  test('shared declared request allowance is honored before claiming provider work',async()=>{
    const {deps,rpc,urls}=fixtureDeps();rpc.budget=capacity({remaining_requests:2});
    const result=await runScheduled(deps,NOW);expect(result.requests).toBeLessThanOrEqual(2);expect(urls).toEqual([]);
  });
});
