import {z} from 'zod';

const identifier=z.string().min(1);
const nullableText=z.string().nullable().default(null);
const nullableNumber=z.number().finite().nonnegative().nullable().default(null);

export const candidateSchema=z.object({
  id:identifier,content_id:identifier,title:z.string(),url:z.string(),
  provider_content_id:identifier,account_id:identifier,
  source_ids:z.array(z.string()).default([]),source_labels:z.array(z.string()).default([]),
  created_at:nullableText,discovered_at:z.string(),discovery_date:z.string(),
  duration:nullableNumber,vod_id:nullableText,vod_offset:nullableNumber,view_count:nullableNumber,
  score:z.number().finite().min(0).max(100).nullable().default(null),
  coverage:z.number().finite().min(0).max(1).default(0),ranking:z.unknown().nullable().default(null),
  states:z.record(z.string(),z.string()).default({}),
  fixture:z.boolean().default(false),provenance:z.string().optional(),
  availability:z.string().default('unknown'),adapter_namespace:z.string().optional(),
}).passthrough();
export type Candidate=z.infer<typeof candidateSchema>;
export const candidatePageSchema=z.object({items:z.array(candidateSchema),total:z.number().int().nonnegative(),next_cursor:z.string().nullable().default(null)}).passthrough();
export type CandidatePage=z.infer<typeof candidatePageSchema>;
export const settingsSchema=z.object({revision:z.number().int().positive(),paused:z.boolean(),live_enabled:z.boolean(),gate_reasons:z.array(z.string()).default([]),fixture_mode:z.boolean().default(false),velocity_permitted:z.boolean().default(false)}).passthrough();
export type MonitoringSettings=z.infer<typeof settingsSchema>;
export const bindingSchema=z.object({source_id:identifier,account_id:z.string().optional(),enabled:z.boolean().default(false),source_label:z.string().optional(),provider_account_id:z.string().optional(),login:z.string().optional(),valid_to:z.string().nullable().optional()}).passthrough();
export const integrationSchema=z.object({namespace:identifier,capability:z.string(),credentials_present:z.boolean(),status:z.string(),source_bindings:z.array(bindingSchema).default([]),display_name:z.string().optional(),gate_reasons:z.array(z.string()).default([]),fixture_mode:z.boolean().default(false)}).passthrough();
export type Integration=z.infer<typeof integrationSchema>;
export const integrationPageSchema=z.object({items:z.array(integrationSchema)}).passthrough();
export const bindingPreviewSchema=z.object({preview_id:identifier,digest:identifier,source_id:identifier,source_revision:z.number().int().positive(),account:z.object({provider_account_id:identifier,login:z.string(),display_name:z.string()}).passthrough(),expires_at:z.string(),warnings:z.array(z.string()).default([]),conflict:z.string().nullable().optional()}).passthrough();
export type BindingPreview=z.infer<typeof bindingPreviewSchema>;
export const runSchema=z.object({id:z.string(),outcome:z.string(),started_at:z.string().nullable().optional(),ended_at:z.string().nullable().optional(),account_id:z.string().optional(),source_label:z.string().optional(),error_code:z.string().nullable().optional(),discovered_count:z.number().nonnegative().optional(),coverage:z.unknown().optional(),fixture:z.boolean().default(false)}).passthrough();
export const runPageSchema=z.object({items:z.array(runSchema),total:z.number().int().nonnegative().optional(),next_cursor:z.string().nullable().optional()}).passthrough();
export type MonitoringRun=z.infer<typeof runSchema>;

const syncTimestamp=z.iso.datetime({offset:true}).nullable().default(null);
export const synchronizationStatusSchema=z.object({
  state:z.enum(['disabled','fixture','pending-config','syncing','partial','stale','paused','quota','conflict','blocked','offline']),
  fixture:z.boolean(),revision:z.number().int().positive(),
  last_success:syncTimestamp,cloud_last_success:syncTimestamp,
  last_error:z.string().max(4000).nullable().default(null),
  pending_ack:z.number().int().nonnegative(),pending_config:z.number().int().nonnegative(),
  live_enabled:z.literal(false),gate_reasons:z.array(z.string().max(4000)),
  coverage:z.string().max(4000).nullable().optional(),
}).strict();
export type SynchronizationState=z.infer<typeof synchronizationStatusSchema>;

export function formatKnown(value:number|string|null|undefined,suffix=''){
  return value===null||value===undefined||value===''?'Unknown':`${value}${suffix}`;
}
export function formatManila(value:string|null|undefined){
  if(!value)return 'Unknown';
  const date=new Date(value);
  if(!Number.isFinite(date.getTime()))return 'Unknown';
  return new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Manila',day:'2-digit',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(date);
}
export function rankingSummary(candidate:Candidate){
  const coverage=`${Math.round(candidate.coverage*100)}% evidence coverage`;
  return candidate.score===null?`Unknown score · ${coverage}`:`${candidate.score.toFixed(1)} provisional · ${coverage}`;
}
export function discoveryStatus(settings:MonitoringSettings){
  if(settings.paused)return 'Monitoring paused';
  if(settings.fixture_mode)return 'Fixture monitoring';
  return settings.live_enabled?'Local monitoring enabled':'Live discovery blocked';
}
export function safeOriginalUrl(value:string){
  try{
    const url=new URL(value);
    const host=url.hostname.toLowerCase();
    if(url.protocol!=='https:'||url.username||url.password||url.port||url.search||url.hash)return null;
    if(!host.includes('.')||host.startsWith('[')||/^\d+(?:\.\d+)*$/.test(host)||/(^|\.)(localhost|local|internal|test|invalid)$/.test(host))return null;
    return url.href;
  }catch{return null;}
}

const milliseconds=z.number().int().min(0).max(Number.MAX_SAFE_INTEGER);
const origin=z.enum(['user','fixture']);
export const manualSegmentSchema=z.object({
  id:identifier,link_id:identifier,start_ms:milliseconds,end_ms:milliseconds.nullable(),
  selection_method:z.enum(['human-selected','user-url']),selection_state:z.enum(['start-only','bounded']),
  origin,revision:z.number().int().positive(),created_at:z.string(),
}).strict().refine(value=>value.end_ms===null||value.end_ms>value.start_ms,{message:'Selection end must be later than start'});
export const manualSchema=z.object({
  id:identifier,platform_id:z.string().nullable(),source_id:z.string().nullable(),url:z.string(),canonical_identity:identifier,
  title:z.string(),notes:z.string(),creator_ids:z.array(z.string()),group_ids:z.array(z.string()),
  discovered_at:z.string(),discovery_date:z.string(),discovery_time:z.string(),priority:z.enum(['high','normal','low']),
  acquisition_status:z.enum(['UNKNOWN','VERIFIED','DENIED']),usage_status:z.enum(['UNKNOWN','VERIFIED','DENIED']),
  origin,fixture:z.boolean(),revision:z.number().int().positive(),
  selection_state:z.enum(['none','start-only','bounded','multiple']),segments:z.array(manualSegmentSchema),
}).strict().refine(value=>value.fixture===(value.origin==='fixture')&&value.segments.every(segment=>segment.origin===value.origin),{message:'Manual origin is inconsistent'});
export type ManualLink=z.infer<typeof manualSchema>;
export const manualPageSchema=z.object({items:z.array(manualSchema),total:z.number().int().nonnegative(),next_cursor:z.string().nullable()}).strict();
export type ManualPage=z.infer<typeof manualPageSchema>;

export const videoSchema=z.object({
  id:identifier,content_id:identifier,account_id:identifier,provider_content_id:identifier,url:z.string(),title:z.string(),
  published_at:nullableText,duration_seconds:nullableNumber,discovered_at:z.string(),discovery_date:z.string(),discovery_time:z.string(),
  reported_live_state:nullableText,actual_start:nullableText,actual_end:nullableText,privacy_status:nullableText,upload_status:nullableText,
  availability:z.string(),content_type:z.literal('UNKNOWN'),highlight_state:z.literal('not-selected'),
  fixture:z.boolean(),provenance:z.enum(['provider','fixture']),source_ids:z.array(z.string()),source_labels:z.array(z.string()),
}).strict();
export type DiscoveredVideo=z.infer<typeof videoSchema>;
export const videoPageSchema=z.object({items:z.array(videoSchema),total:z.number().int().nonnegative(),next_cursor:z.string().nullable()}).strict();
export type VideoPage=z.infer<typeof videoPageSchema>;

export function parseManualBounds(start:string,end:string):{start_ms?:number;end_ms?:number}{
  function parse(value:string){
    if(!/^[0-9]+(?:\.[0-9]{1,3})?$/.test(value))throw new Error('Use nonnegative seconds with at most three decimal places.');
    const [seconds,fraction='']=value.split('.');
    const result=BigInt(seconds)*1000n+BigInt(fraction.padEnd(3,'0'));
    if(result>BigInt(Number.MAX_SAFE_INTEGER))throw new Error('Timestamp exceeds the supported safe range.');
    return Number(result);
  }
  if(!start&&end)throw new Error('Enter a start timestamp before an end.');
  if(!start)return {};
  const start_ms=parse(start);
  if(!end)return {start_ms};
  const end_ms=parse(end);
  if(end_ms<=start_ms)throw new Error('End timestamp must be later than start.');
  return {start_ms,end_ms};
}

export function safeManualUrl(value:string){
  const generic=safeOriginalUrl(value);
  if(generic)return generic;
  try{
    const url=new URL(value),host=url.hostname.toLowerCase();
    if(url.protocol!=='https:'||url.username||url.password||url.port||url.hash||!['www.youtube.com','youtube.com','m.youtube.com','youtu.be'].includes(host))return null;
    const keys=[...url.searchParams.keys()];
    if(new Set(keys).size!==keys.length||keys.some(key=>!['v','t','start'].includes(key)))return null;
    const path=url.pathname.replace(/\/+$/,'');
    const video=host==='youtu.be'?path.slice(1):path==='/watch'?url.searchParams.get('v'):path.startsWith('/shorts/')||path.startsWith('/live/')?path.split('/')[2]:null;
    if(!video||!/^[A-Za-z0-9_-]{1,200}$/.test(video))return null;
    if(path!=='/watch'&&url.searchParams.has('v'))return null;
    for(const [key,val] of url.searchParams){
      if(key==='v')continue;
      if(key==='start'?!/^[0-9]+$/.test(val):!(/^[0-9]+$/.test(val)||/^(?=.+)(?:[0-9]+h)?(?:[0-9]+m)?(?:[0-9]+s)?$/.test(val)))return null;
    }
    return url.href;
  }catch{return null;}
}
