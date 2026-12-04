/** Bounded data contracts. Provider text is never evaluated or logged. */
import { z } from 'zod';
import type { Budget } from './limits';

export class MonitorError extends Error {
  constructor(readonly code: string, readonly retryAt?: string, readonly permanent = false, readonly status?: number) { super(code); this.name = 'MonitorError'; }
}
export const timestamp = z.string().max(64).refine(value => /(?:Z|[+-]\d\d:\d\d)$/.test(value) && Number.isFinite(Date.parse(value)), 'aware_timestamp');
const uuid = z.uuid();
const identifier = z.string().regex(/^[A-Za-z0-9_-]{1,200}$/);
const cursor = z.string().min(1).max(2048).regex(/^[\x21-\x7e]+$/).nullable();
export const leaseSchema = z.strictObject({
  lease_id: uuid, work_id: uuid, account_id: uuid, scope_id: uuid,
  namespace: z.string().regex(/^[a-z][a-z0-9_-]{0,63}$/), provider_account_id: identifier,
  project_reference: z.string().regex(/^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$/), uploads_playlist_id: identifier.nullable(),
  authority_generation: z.number().int().nonnegative(), config_generation: z.string().regex(/^[0-9a-f]{64}$/),
  policy_generation: z.string().min(1).max(120), policy_expires_at: timestamp,
  metrics_permitted: z.boolean(), ranking_permitted: z.boolean(), provenance: z.enum(['fixture','provider']),
  fence: z.number().int().positive(), attempts: z.number().int().positive(), expires_at: timestamp,
  provider_cursor: cursor, window_start: timestamp.nullable(), window_end: timestamp.nullable(), scan_mode: z.enum(['head','backfill']).default('head')
});
export type AccountLease = z.infer<typeof leaseSchema>;
export interface MetadataItem {
  provider_content_id: string; url: string; title: string; created_at: string | null;
  duration: number | null; vod_id: string | null; vod_offset: number | null;
  language: string | null; view_count: number | null; availability: 'available' | 'unavailable';
}
export interface DiscoveryPage { items: MetadataItem[]; next_cursor: string | null; complete: boolean; observed_at: string; }
export type FetchLike = (input: string | URL | Request, init?: RequestInit) => Promise<Response>;
export interface RpcClient { readonly bytesRead?:number; call(name: string, payload: Record<string, unknown>): Promise<unknown>; }
export interface CredentialSnapshot { namespace: string; generation: string; expires_at: string; token: string; client_id: string; }
export interface SecretSession {
  snapshot(namespace: string, projectReference: string): CredentialSnapshot | undefined;
  /** Any renewal HTTP must use this callback; at most one auth request is admitted. */
  renew?(namespace: string, projectReference: string, authRequest: (params: URLSearchParams) => Promise<unknown>): Promise<boolean>;
}
export interface MonitorDependencies {
  enabled?: boolean; fixture: boolean; rpc: RpcClient; sessions: SecretSession; fetch: FetchLike;
  budget: Budget; clock: () => Date; random?: () => number;
  origins?: {twitch: string; youtube: string; twitchAuth?: string};
}
export interface AdapterDependencies { request: (endpoint: string, params: Record<string,string|number>) => Promise<unknown>; clock: () => Date; }
export interface RunResult { status: 'disabled'|'blocked'|'offline'|'quota'|'idle'|'complete'|'partial'; accounts: number; discovered: number; requests: number; errors: string[]; capacity?: string; }
export function object(value: unknown): Record<string,unknown> {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) throw new MonitorError('invalid_response');
  return value as Record<string,unknown>;
}
export function text(value: unknown, max = 2000): string {
  if (typeof value !== 'string' || value.length > max || /[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/.test(value)) throw new MonitorError('invalid_response');
  return value;
}
export function id(value: unknown): string { const result=identifier.safeParse(value); if(!result.success)throw new MonitorError('invalid_response'); return result.data; }
export function date(value: unknown): string | null {
  if (value === null || value === undefined || value === '') return null;
  const parsed=timestamp.safeParse(value); if(!parsed.success)throw new MonitorError('invalid_response');
  return new Date(parsed.data).toISOString();
}
export function number(value: unknown, integer = false): number | null {
  if(value===null || value===undefined)return null;
  if(typeof value!=='number' || !Number.isFinite(value) || value<0 || integer&&!Number.isSafeInteger(value))throw new MonitorError('invalid_response');
  return value;
}
export function nextCursor(value: unknown): string | null { const result=cursor.safeParse(value??null); if(!result.success)throw new MonitorError('invalid_response');return result.data; }
