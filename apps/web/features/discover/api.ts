import {listing,request,type Entity} from '../creators/api';
import type {Kind} from '../creators/schemas';
import {buildCandidateQuery,type CandidateFilters} from './filters';
import {candidatePageSchema,candidateSchema,runPageSchema,settingsSchema,integrationPageSchema,bindingPreviewSchema,manualSchema,manualPageSchema,videoPageSchema,synchronizationStatusSchema} from './schemas';

export async function getCandidates(filters:CandidateFilters,cursor?:string|null){
  return candidatePageSchema.parse(await request(`/discovery/candidates?${buildCandidateQuery(filters,cursor)}`));
}
export async function getCandidate(id:string){return candidateSchema.parse(await request(`/discovery/candidates/${encodeURIComponent(id)}`));}
export async function getSettings(){return settingsSchema.parse(await request('/discovery/settings'));}
export async function getIntegrations(){return integrationPageSchema.parse(await request('/integrations'));}
export async function getRuns(){return runPageSchema.parse(await request('/discovery/runs?limit=10'));}
export async function setMonitoringPaused(paused:boolean,expected_revision:number){return settingsSchema.parse(await request('/discovery/settings','PATCH',{expected_revision,patch:{paused}}));}
export function queueRefresh(source?:Entity){
  return request<{id?:string;job_id?:string;state?:string;status?:string}>('/discovery/refresh','POST',source?{source_id:source.id,expected_revision:source.revision}:{});
}
export async function previewBinding(source:Entity){return bindingPreviewSchema.parse(await request('/discovery/bindings/preview','POST',{source_id:source.id,expected_revision:source.revision}));}
export function confirmBinding(preview:{preview_id:string;digest:string;source_revision:number}){
  return request('/discovery/bindings/confirm','POST',{preview_id:preview.preview_id,digest:preview.digest,expected_revision:preview.source_revision,enabled:true});
}
export async function getConfigurationOptions(kind:Kind){
  const items:Entity[]=[];
  let offset=0;
  while(true){
    const page=await listing(kind,'',offset);
    items.push(...page.items);
    if(!page.items.length||items.length>=page.total)return items;
    offset+=page.items.length;
  }
}

export type DiscoveryLinkFilters={source_id?:string;creator_id?:string;group_id?:string;discovery_date?:string};
function linkQuery(filters:DiscoveryLinkFilters,cursor?:string|null){
  const params=new URLSearchParams({limit:'50'});
  for(const [key,value] of Object.entries(filters)){if(value)params.set(key,value);}
  if(cursor)params.set('cursor',cursor);
  return params;
}
export async function getManualLinks(filters:DiscoveryLinkFilters={},cursor?:string|null){return manualPageSchema.parse(await request(`/discovery/manual/links?${linkQuery(filters,cursor)}`));}
export async function createManualLink(input:Record<string,unknown>,key:string){return manualSchema.parse(await request('/discovery/manual/links','POST',input,false,{'Idempotency-Key':key}));}
export async function updateManualLink(id:string,patch:Record<string,unknown>,expected_revision:number){return manualSchema.parse(await request(`/discovery/manual/links/${encodeURIComponent(id)}`,'PATCH',{expected_revision,patch}));}
export async function addManualSegment(id:string,input:{expected_link_revision:number;start_ms:number;end_ms?:number},key:string){return manualSchema.parse(await request(`/discovery/manual/links/${encodeURIComponent(id)}/segments`,'POST',input,false,{'Idempotency-Key':key}));}
export async function getVideos(filters:DiscoveryLinkFilters={},cursor?:string|null){return videoPageSchema.parse(await request(`/discovery/videos?${linkQuery(filters,cursor)}`));}
export async function getYouTubeRuns(){return runPageSchema.parse(await request('/discovery/youtube/runs?limit=10'));}
export function queueYouTubeRefresh(source?:Entity){return request('/discovery/youtube/refresh','POST',source?{source_id:source.id,expected_revision:source.revision}:{});}

export async function getSynchronizationStatus(){return synchronizationStatusSchema.parse(await request('/synchronization/status'));}
export async function refreshSynchronization(){return synchronizationStatusSchema.parse(await request('/synchronization/refresh','POST',{}));}
export async function setSynchronizationPaused(paused:boolean,expected_revision:number){
  return synchronizationStatusSchema.parse(await request('/synchronization/pause','POST',{paused,expected_revision}));
}
