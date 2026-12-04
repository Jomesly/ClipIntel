/** Bounded metadata turns. The RPC service owns all durable work and retries. */
import { capacityState, type Permit } from './limits';
import { leaseSchema, MonitorError, object, timestamp } from './models';
import type { AccountLease, CredentialSnapshot, MonitorDependencies, RunResult } from './models';
import { fetchJson, fixedOrigin } from './rpc';
import { discoverPage as discoverTwitch } from './adapters/twitch';
import { discoverPage as discoverYouTube } from './adapters/youtube';

const ADAPTERS:Record<string,typeof discoverTwitch>={twitch:discoverTwitch,youtube:discoverYouTube};
const PARAMETERS:Record<string,ReadonlySet<string>>={clips:new Set(['broadcaster_id','started_at','ended_at','first','after']),playlistItems:new Set(['part','playlistId','maxResults','fields','pageToken']),videos:new Set(['part','id','maxResults','fields'])};
function current(deps:MonitorDependencies,lease:AccountLease,credential:CredentialSnapshot):void {
  const now=deps.clock().getTime();
  if(!deps.enabled||deps.sessions.snapshot(lease.namespace,lease.project_reference)?.generation!==credential.generation)throw new MonitorError('credentials_changed');
  if(now>=Date.parse(credential.expires_at))throw new MonitorError('credentials_unavailable',undefined,true);
  if(now>=Date.parse(lease.expires_at)||now>=Date.parse(lease.policy_expires_at))throw new MonitorError('stale_lease',undefined,true);
}
async function key(value:string):Promise<string>{
  const bytes=new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(value)));
  return [...bytes].map(value=>value.toString(16).padStart(2,'0')).join('');
}
async function invocation(value:string):Promise<string>{const digest=await key(value);return `${digest.slice(0,8)}-${digest.slice(8,12)}-4${digest.slice(13,16)}-8${digest.slice(17,20)}-${digest.slice(20,32)}`;}
function retryAt(deps:MonitorDependencies,attempts:number,error:MonitorError):string {
  const jitter=deps.random?.()??Math.random();const fraction=Number.isFinite(jitter)?Math.max(0,Math.min(1,jitter)):0;
  const delay=Math.min(30*2**Math.max(0,attempts-1),1800)*(1+.2*fraction);
  const generated=deps.clock().getTime()+delay*1000;
  return new Date(Math.max(generated,error.retryAt?Date.parse(error.retryAt):generated)).toISOString();
}
function sanitized(error:unknown):MonitorError{return error instanceof MonitorError?error:new MonitorError('cloud_unavailable');}

export async function runScheduled(deps:MonitorDependencies,scheduledAt:string):Promise<RunResult>{
  const result:RunResult={status:'disabled',accounts:0,discovered:0,requests:0,errors:[]};
  if(deps.enabled!==true)return result;
  // No boolean or supplied environment can opt this fixture release into live traffic.
  if(!deps.fixture){result.status='blocked';result.errors=['live_cloud_activation_not_approved'];return result;}
  let origins:{twitch:string;youtube:string;twitchAuth:string};
  try{
    timestamp.parse(scheduledAt);
    origins={twitch:fixedOrigin(deps.origins?.twitch??'https://twitch.invalid',true),youtube:fixedOrigin(deps.origins?.youtube??'https://youtube.invalid',true),twitchAuth:fixedOrigin(deps.origins?.twitchAuth??'https://auth.invalid',true)};
  }catch{result.status='blocked';result.errors=['invalid_configuration'];return result;}
  const rpc=async(permit:Permit,name:string,payload:Record<string,unknown>)=>{
    const before=deps.rpc.bytesRead;
    let value:unknown;
    try{value=await deps.budget.external(permit,()=>deps.rpc.call(name,payload));}
    finally{if(before!==undefined)deps.budget.addBytes(Math.max(0,(deps.rpc.bytesRead??before)-before));}
    const bytes=new TextEncoder().encode(JSON.stringify(value)).byteLength;
    if(bytes>262144)throw new MonitorError('response_too_large');
    // Injected object transports have no wire bytes; their serialized fixture
    // profile is explicitly measured separately from native-fetch bytes.
    if(before===undefined)deps.budget.addBytes(bytes);return value;
  };
  const healthPermit=deps.budget.reserve(1);
  if(!healthPermit){result.status='quota';return result;}
  let resourceState:ReturnType<typeof capacityState>;
  try{
    const health=object(await rpc(healthPermit,'read_health',{}));resourceState=capacityState(health.budget,deps.clock());
    if(resourceState!=='unknown')deps.budget.restrict(Number(object(health.budget).remaining_requests));
  }catch{result.status='offline';result.errors=['cloud_unavailable'];result.requests=deps.budget.used;return result;}
  finally{healthPermit.release();}
  result.capacity=resourceState;
  if(resourceState==='unknown'||resourceState==='stopped'){
    result.status=resourceState==='unknown'?'blocked':'quota';result.requests=deps.budget.used;return result;
  }
  let failed=false;
  const pacing=new Map<string,{remaining:number;reset_at:string}>();
  for(let index=0;index<4;index++){
    // Claim plus failure report are protected even if no provider work can fit.
    const permit=deps.budget.reserve(2);if(!permit)break;
    let lease:AccountLease|undefined;
    try{
      const claimed=object(await rpc(permit,'claim_due',{invocation_id:await invocation(scheduledAt+':'+index),limit:1}));
      if(Object.keys(claimed).some(key=>!['leases','budget','replayed'].includes(key)))throw new MonitorError('invalid_response');
      if(claimed.replayed===true)break;
      if(!Array.isArray(claimed.leases)||claimed.leases.length>1)throw new MonitorError('invalid_response');
      if(!claimed.leases.length)break;
      const parsed=leaseSchema.safeParse(claimed.leases[0]);if(!parsed.success)throw new MonitorError('invalid_response');lease=parsed.data;result.accounts++;
      const state=capacityState(claimed.budget,deps.clock());
      if(state==='unknown'||state==='stopped'||state==='throttled'&&lease.scan_mode==='backfill')throw new MonitorError('budget_yield');
      if(lease.provenance!=='fixture')throw new MonitorError('provenance_mismatch',undefined,true);
      if(lease.attempts>5)throw new MonitorError('attempts_exhausted',undefined,true);
      const adapter=ADAPTERS[lease.namespace];if(!adapter)throw new MonitorError('unsupported_adapter',undefined,true);
      let credential=deps.sessions.snapshot(lease.namespace,lease.project_reference);
      if(!credential||credential.namespace!==lease.namespace||!timestamp.safeParse(credential.expires_at).success||Date.parse(credential.expires_at)<=deps.clock().getTime()||!/^[\x21-\x7e]{1,8192}$/.test(credential.token)||!/^[A-Za-z0-9_-]{1,200}$/.test(credential.client_id))throw new MonitorError('credentials_unavailable',undefined,true);
      // YouTube has two endpoints; Twitch admits one 401 replay and one renewal.
      // Each provider send needs quota reservation + attempted receipt + HTTP.
      // The completion/failure slot cannot be stolen by another account.
      if(!permit.extend(lease.namespace==='youtube'?7:8))throw new MonitorError('budget_yield');
      const deadline=Math.min(deps.clock().getTime()+30000,Date.parse(lease.expires_at)-30000,Date.parse(lease.policy_expires_at));
      if(deadline<=deps.clock().getTime())throw new MonitorError('stale_lease',undefined,true);
      const work=lease;let providerCalls=0;let renewed=false;
      let rateLimit:{remaining:number;reset_at:string}|undefined;
      const request=async(endpoint:string,params:Record<string,string|number>):Promise<unknown>=>{
        if(!PARAMETERS[endpoint] || work.namespace==='twitch'&&endpoint!=='clips' || work.namespace==='youtube'&&endpoint==='clips')throw new MonitorError('endpoint_forbidden',undefined,true);
        let replay=false;
        for(;;){
          if(providerCalls>=2)throw new MonitorError('provider_page_budget');
          current(deps,work,credential!);
          const pace=pacing.get(work.project_reference);
          if(work.namespace==='twitch'&&pace?.remaining===0&&Date.parse(pace.reset_at)>deps.clock().getTime())throw new MonitorError('rate_limited',pace.reset_at);
          const query=new URLSearchParams();
          for(const [name,value] of Object.entries(params)){
            if(!PARAMETERS[endpoint].has(name)||typeof value!=='string'&&typeof value!=='number'||String(value).length>4096||/[\x00-\x1f\x7f]/.test(String(value))||String(value).includes(credential!.token))throw new MonitorError('invalid_request',undefined,true);
            query.set(name,String(value));
          }
          const operation=work.work_id+':'+work.fence+':'+work.attempts+':'+endpoint+':'+(await key((work.provider_cursor??'')+':'+providerCalls)).slice(0,32);
          const reservation=object(await rpc(permit,'reserve_quota',{project_reference:work.project_reference,endpoint,operation_id:operation+':reserve',work_id:work.work_id,lease_id:work.lease_id,fence:work.fence}));
          if(typeof reservation.reservation_id!=='string')throw new MonitorError('quota_exhausted');
          current(deps,work,credential!);
          const attempted=object(await rpc(permit,'record_attempt',{reservation_id:reservation.reservation_id,operation_id:operation+':attempt',work_id:work.work_id,lease_id:work.lease_id,fence:work.fence}));
          if(attempted.accepted!==true)throw new MonitorError('quota_exhausted');
          current(deps,work,credential!);providerCalls++;
          try{
            const url=(work.namespace==='twitch'?origins.twitch+'/helix/':origins.youtube+'/youtube/v3/')+endpoint+'?'+query;
            const headers:Record<string,string>=work.namespace==='twitch'?{Authorization:'Bearer '+credential!.token,'Client-Id':credential!.client_id}:{'X-goog-api-key':credential!.token};
            const data=await deps.budget.external(permit,()=>fetchJson(deps.fetch,url,{method:'GET',headers},deadline,deps.clock,count=>deps.budget.addBytes(count),headers=>{
              if(work.namespace!=='twitch')return;
              const remaining=headers.get('ratelimit-remaining'),reset=headers.get('ratelimit-reset');
              if(remaining!==null&&reset!==null&&/^\d{1,10}$/.test(remaining)&&/^\d{1,12}$/.test(reset)){
                const resetTime=Number(reset)*1000;
                if(resetTime>deps.clock().getTime()&&resetTime<=deps.clock().getTime()+86400000){rateLimit={remaining:Number(remaining),reset_at:new Date(resetTime).toISOString()};pacing.set(work.project_reference,rateLimit);}
              }
            }));
            current(deps,work,credential!);
            if(JSON.stringify(data).includes(credential!.token))throw new MonitorError('credential_echo',undefined,true);
            return data;
          }catch(error){
            const problem=sanitized(error);
            if(problem.status===429&&problem.retryAt&&work.namespace==='twitch'){rateLimit={remaining:0,reset_at:problem.retryAt};pacing.set(work.project_reference,rateLimit);}
            if(problem.status!==401||replay||renewed||work.namespace!=='twitch'||!deps.sessions.renew)throw problem;
            renewed=true;replay=true;
            let authSent=false;
            const restored=await deps.sessions.renew(work.namespace,work.project_reference,async params=>{
              if(authSent||!(params instanceof URLSearchParams))throw new MonitorError('auth_budget');authSent=true;
              return deps.budget.external(permit,()=>fetchJson(deps.fetch,origins.twitchAuth+'/oauth2/token',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:params.toString()},deadline,deps.clock,count=>deps.budget.addBytes(count)));
            });
            if(!restored)throw new MonitorError('authentication',undefined,true,401);
            credential=deps.sessions.snapshot(work.namespace,work.project_reference);
            if(!credential)throw new MonitorError('credentials_unavailable',undefined,true);
          }
        }
      };
      const page=await adapter(work,{request,clock:deps.clock});current(deps,work,credential!);
      const commit=object(await rpc(permit,'commit_discovery',{lease_id:work.lease_id,fence:work.fence,authority_generation:work.authority_generation,config_generation:work.config_generation,
        operation_id:work.work_id+':page:'+(await key(work.provider_cursor??'')).slice(0,32),page,...(rateLimit?{rate_limit:rateLimit}:{})}));
      if(commit.accepted!==true)throw new MonitorError('stale_commit',undefined,true);
      current(deps,work,credential!);
      result.discovered+=page.items.length;
    }catch(error){
      failed=true;const problem=sanitized(error);result.errors.push(problem.code);
      if(lease){
        try{await rpc(permit,'record_failure',{lease_id:lease.lease_id,fence:lease.fence,operation_id:lease.work_id+':failure:'+lease.fence+':'+lease.attempts,code:problem.code,
          permanent:problem.permanent||lease.attempts>=5,retry_at:retryAt(deps,lease.attempts,problem),...(lease.namespace==='twitch'&&pacing.has(lease.project_reference)?{rate_limit:pacing.get(lease.project_reference)}:{})});}catch{result.errors.push('failure_ack_unknown');}
      }
    }finally{permit.release();}
  }
  result.status=failed?'partial':result.accounts?'complete':'idle';result.requests=deps.budget.used;return result;
}
