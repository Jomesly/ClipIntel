/** Native fetch only, exact origin, no redirects and bounded decoded response. */
import type { FetchLike, RpcClient } from './models';
import { MonitorError, object } from './models';

export const MONITOR_RPCS = new Set(['claim_due','reserve_quota','record_attempt','commit_discovery','record_failure','read_health']);
export function fixedOrigin(value: string, fixture: boolean, suffix?: string): string {
  try {
    const url=new URL(value);
    if(url.protocol!=='https:'||url.username||url.password||url.port||url.pathname!=='/'||url.search||url.hash)throw new Error();
    if(fixture ? !/^[a-z][a-z0-9-]*\.invalid$/.test(url.hostname) : !suffix || !new RegExp(`^[a-z0-9]+\\.${suffix.replaceAll('.','\\.')}$`).test(url.hostname))throw new Error();
    return url.origin;
  } catch {throw new MonitorError('origin_forbidden');}
}
export async function boundedJson(response: Response, limit = 262144, onBytes?: (count:number)=>void): Promise<unknown> {
  const declared=response.headers.get('content-length');
  if(declared && (!/^\d+$/.test(declared)||Number(declared)>limit)){await response.body?.cancel();throw new MonitorError('response_too_large');}
  const reader=response.body?.getReader();if(!reader)throw new MonitorError('invalid_response');
  const chunks:Uint8Array[]=[];let bytes=0;
  try {
    for(;;){const {done,value}=await reader.read();if(done)break;bytes+=value.byteLength;onBytes?.(value.byteLength);if(bytes>limit)throw new MonitorError('response_too_large');chunks.push(value);}
    const combined=new Uint8Array(bytes);let offset=0;for(const chunk of chunks){combined.set(chunk,offset);offset+=chunk.byteLength;}
    try{return JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(combined));}catch{throw new MonitorError('invalid_response');}
  } finally {await reader.cancel().catch(()=>{});reader.releaseLock();}
}
export async function fetchJson(fetch: FetchLike, url: string, init: RequestInit, deadline: number, clock: () => Date, onBytes?: (count:number)=>void, onHeaders?: (headers:Headers)=>void): Promise<unknown> {
  const milliseconds=deadline-clock().getTime();if(milliseconds<=0)throw new MonitorError('request_timeout');
  const controller=new AbortController();let timer:ReturnType<typeof setTimeout>|undefined;
  const timeout=new Promise<never>((_,reject)=>{timer=setTimeout(()=>{controller.abort();reject(new MonitorError('request_timeout'));},Math.min(milliseconds,30000));});
  try {
    return await Promise.race([(async()=>{
      let response:Response;
      try{response=await fetch(url,{...init,redirect:'manual',signal:controller.signal,cache:'no-store'});}catch{throw new MonitorError('network_unavailable');}
      onHeaders?.(response.headers);
      if(response.status>=300&&response.status<400){await response.body?.cancel();throw new MonitorError('redirect_forbidden');}
      if(!response.ok){
        const retry=response.headers.get('retry-after');let retryAt:string|undefined;
        if(retry){const seconds=/^\d{1,8}$/.test(retry)?Number(retry):NaN;const date=Number.isFinite(seconds)?clock().getTime()+Math.min(seconds,86400)*1000:Date.parse(retry);if(Number.isFinite(date))retryAt=new Date(Math.min(clock().getTime()+86400000,Math.max(clock().getTime()+1000,date))).toISOString();}
        await response.body?.cancel();
        throw new MonitorError(response.status===401?'authentication':response.status===403?'permission_denied':response.status===429?'rate_limited':response.status>=500?'provider_unavailable':'provider_rejected',retryAt,response.status===403||response.status>=400&&response.status<500&&![401,429].includes(response.status),response.status);
      }
      return await boundedJson(response,262144,onBytes);
    })(),timeout]);
  } finally {if(timer!==undefined)clearTimeout(timer);controller.abort();}
}
interface RpcOptions {origin:string;fixture:boolean;fetch:FetchLike;credentials:()=>{token:string;generation:string}|undefined;clock?:()=>Date;}
export class FixedRpcClient implements RpcClient {
  bytesRead=0;
  private readonly origin:string;
  constructor(private readonly options:RpcOptions){this.origin=fixedOrigin(options.origin,options.fixture,'supabase.co');}
  async call(name:string,payload:Record<string,unknown>):Promise<unknown>{
    if(!this.options.fixture)throw new MonitorError('live_cloud_activation_not_approved');
    if(!MONITOR_RPCS.has(name))throw new MonitorError('rpc_forbidden',undefined,true);
    const session=this.options.credentials();if(!session || !/^[\x21-\x7e]{1,8192}$/.test(session.token))throw new MonitorError('credentials_unavailable');
    const body=JSON.stringify({request:payload});if(new TextEncoder().encode(body).byteLength>262144||body.includes(session.token))throw new MonitorError('invalid_request');
    const now=this.options.clock??(()=>new Date());
    const data=await fetchJson(this.options.fetch,this.origin+'/rest/v1/rpc/'+name,{method:'POST',headers:{Authorization:'Bearer '+session.token,'Content-Type':'application/json'},body},now().getTime()+30000,now,count=>{this.bytesRead+=count;});
    if(this.options.credentials()?.generation!==session.generation)throw new MonitorError('credentials_changed');
    return object(data);
  }
}
