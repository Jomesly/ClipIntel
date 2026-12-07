import {request} from '../creators/api';
import {finalFilesSchema,importFilesSchema,localProfilesSchema,mediaJobSchema,mediaPageSchema,mediaReadinessSchema,reviewResultSchema,type MediaReview} from './schemas';

export async function getMediaStatus(){return mediaReadinessSchema.parse(await request('/media/status'));}
export async function getMedia(state:'Verify'|'Approved'='Verify'){
  return mediaPageSchema.parse(await request(`/media?limit=50&offset=0&state=${state}`));
}
export async function getLocalProfiles(){return localProfilesSchema.parse(await request('/media/profiles'));}
export async function getImportFiles(profileId:string){return importFilesSchema.parse(await request(`/media/import-files?profile_id=${encodeURIComponent(profileId)}`));}
export async function getFinalFiles(clipId:string){return finalFilesSchema.parse(await request(`/media/final-files?clip_id=${encodeURIComponent(clipId)}`));}
export function importLocal(fileToken:string,operationId:string,authorization:Record<string,unknown>,selection:{start_ms:number;end_ms:number}){
  return request<{job_id:string;state:string;origin:'user'|'fixture'}>('/media/import','POST',{file_token:fileToken,operation_id:operationId,authorization,selections:[selection]});
}
export async function getMediaJob(jobId:string){return mediaJobSchema.parse(await request(`/media/jobs/${encodeURIComponent(jobId)}`));}
export async function saveReview(clipId:string,review:MediaReview){
  return reviewResultSchema.parse(await request(`/media/clips/${encodeURIComponent(clipId)}/review`,'POST',review));
}
export function validateFinal(clipId:string,fileToken:string,expectedRevision:number){
  return request(`/media/clips/${encodeURIComponent(clipId)}/validate-final`,'POST',{file_token:fileToken,expected_revision:expectedRevision});
}
export function cancelMediaJob(jobId:string,expectedRevision:number){
  return request<{job_id:string;state:string;revision:number}>(`/media/jobs/${encodeURIComponent(jobId)}/cancel`,'POST',{expected_revision:expectedRevision});
}
export async function validateFinalFile(clipId:string,fileToken:string,expectedRevision:number){
  return request(`/media/clips/${encodeURIComponent(clipId)}/validate-final`,'POST',{file_token:fileToken,expected_revision:expectedRevision});
}
