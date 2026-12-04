import golden from '../../../tests/fixtures/synchronization/worker-golden-v1.json';
import type { AccountLease, MonitorDependencies, RpcClient, SecretSession } from '../src/models';
import { Budget } from '../src/limits';

export const NOW = '2026-11-29T16:00:00.000Z';
export const OWNER = '11111111-1111-4111-8111-111111111111';
export const fixtureGolden = golden;
export function lease(index = 1, namespace = 'twitch'): AccountLease {
  const id = `00000000-0000-4000-8000-${String(index).padStart(12, '0')}`;
  return { lease_id: id, work_id: id, account_id: id, scope_id: id, namespace,
    provider_account_id: namespace === 'youtube' ? 'UCfixture' : '1234', project_reference: 'fixture-project',
    uploads_playlist_id: namespace === 'youtube' ? 'UUfixture' : null,
    authority_generation: 1, config_generation: 'a'.repeat(64), policy_generation: 'fixture-v1',
    policy_expires_at: '2026-11-30T16:00:00.000Z', metrics_permitted: true, ranking_permitted: namespace === 'twitch',
    provenance: 'fixture', fence: 1, attempts: 1, expires_at: '2026-11-29T16:02:00.000Z', provider_cursor: null,
    window_start: '2026-11-29T15:00:00.000Z', window_end: '2026-11-29T16:00:00.000Z', scan_mode: 'head' };
}
export function capacity(changes: Record<string, unknown> = {}) {
  return { observed_at: NOW, database_bytes: 1000, database_limit_bytes: 400000000,
    egress_bytes: 1000, egress_limit_bytes: 4000000000, remaining_requests: 20, ...changes };
}
export class DurableRpc implements RpcClient {
  calls: Array<{name: string; payload: Record<string, unknown>}> = [];
  commits: Array<Record<string, unknown>> = [];
  failures: Array<Record<string, unknown>> = [];
  queue: AccountLease[];
  attempts = new Map<string, number>();
  claimed = new Set<string>();
  invocations = new Map<string,unknown>();
  active = new Map<string,AccountLease>();
  budget = capacity();
  down = false;
  staleCommit = false;
  constructor(accounts: AccountLease[] = [lease()]) { this.queue = accounts; }
  async call(name: string, payload: Record<string, unknown>): Promise<unknown> {
    this.calls.push({name, payload});
    if (this.down) throw new Error('fixture database unavailable');
    if (name === 'read_health') return {owner_id: OWNER, server_time: NOW, authorities: [], quotas: [], budget: this.budget};
    if (name === 'claim_due') {
      const previous=this.invocations.get(String(payload.invocation_id));if(previous)return {...previous as Record<string,unknown>,replayed:true};
      const account = this.queue.shift();
      if (!account) return {leases: [], budget: this.budget};
      const n = (this.attempts.get(account.work_id) ?? 0) + 1;
      this.attempts.set(account.work_id, n); this.claimed.add(account.work_id);this.active.set(account.lease_id,account);
      const result={leases: [{...account, attempts: n}], budget: this.budget};this.invocations.set(String(payload.invocation_id),result);return result;
    }
    if (name === 'reserve_quota') return {reservation_id: `20000000-0000-4000-8000-${String(this.calls.length).padStart(12, '0')}`};
    if (name === 'record_attempt') return {accepted: true};
    if (name === 'commit_discovery') {
      if(Object.keys(payload).some(key=>!['lease_id','fence','authority_generation','config_generation','operation_id','page','rate_limit'].includes(key)))throw new Error('strict RPC commit keys');
      if (this.staleCommit) return {accepted: false, code: 'stale_lease'};
      this.commits.push(payload); this.claimed.delete(this.active.get(String(payload.lease_id))?.work_id??'');
      return {accepted: true, complete: (payload.page as {complete:boolean}).complete, next_cursor: (payload.page as {next_cursor:string|null}).next_cursor};
    }
    if (name === 'record_failure') {
      if(Object.keys(payload).some(key=>!['lease_id','fence','authority_generation','config_generation','operation_id','code','retry_at','permanent','rate_limit'].includes(key)))throw new Error('strict RPC failure keys');
      this.failures.push(payload);const work=this.active.get(String(payload.lease_id))?.work_id??'';this.claimed.delete(work);
      if (payload.code === 'budget_yield') this.attempts.set(work, (this.attempts.get(work) ?? 1)-1);
      return {accepted: true};
    }
    throw new Error(`unsupported fixture RPC: ${name}`);
  }
}
export function fixtureSession(): SecretSession & {generation: string; missing: boolean; expires: string; renewals: number} {
  return {generation:'fixture-session-1', missing:false, expires:'2026-11-29T17:00:00.000Z', renewals:0,
    snapshot(namespace: string) {
      if (this.missing) return undefined;
      return {generation:this.generation, namespace, expires_at:this.expires, token:'SYNTHETIC-NONSECRET', client_id:'fixture-client'};
    },
    async renew() { this.renewals++; this.generation = 'fixture-renewed'; return false; }
  };
}
export function fixtureDeps(accounts: AccountLease[] = [lease()]) {
  const rpc = new DurableRpc(accounts); const sessions = fixtureSession(); const urls: string[] = [];
  const deps: MonitorDependencies = { fixture: true, enabled: true, rpc, sessions,
    budget: new Budget(), clock: () => new Date(NOW), random: () => 0,
    fetch: async (input, init) => {
      urls.push(String(input));
      if (String(input).includes('/playlistItems')) return Response.json(golden.youtube_uploads);
      if (String(input).includes('/videos')) return Response.json(golden.youtube_details);
      return Response.json(golden.twitch);
    }
  };
  return {deps,rpc,sessions,urls};
}
