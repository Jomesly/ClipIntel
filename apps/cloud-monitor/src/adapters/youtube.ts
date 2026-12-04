/** Optional official uploads/detail metadata adapter. Never downloads or scores. */
import { date,id,MonitorError,nextCursor,object,text } from '../models';
import type { AccountLease,AdapterDependencies,DiscoveryPage,MetadataItem } from '../models';

function duration(value:unknown):number|null {
  if(value===null||value===undefined)return null;
  if(typeof value!=='string'||value.length>64)throw new MonitorError('invalid_response');
  const match=/^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$/.exec(value);
  if(!match||!match.slice(1).some(Boolean)||(value.includes('T')&&!match.slice(2).some(Boolean)))throw new MonitorError('invalid_response');
  const result=Number(match[1]??0)*86400+Number(match[2]??0)*3600+Number(match[3]??0)*60+Number(match[4]??0);
  if(!Number.isFinite(result)||result>Number.MAX_SAFE_INTEGER/1000)throw new MonitorError('invalid_response');return result;
}
function rows(value:unknown):unknown[]{const data=object(value);if(!Array.isArray(data.items)||data.items.length>50)throw new MonitorError('invalid_response');return data.items;}
export async function discoverPage(lease:AccountLease,deps:AdapterDependencies):Promise<DiscoveryPage>{
  if(!lease.uploads_playlist_id)throw new MonitorError('source_unresolved');
  const params:Record<string,string|number>={part:'snippet,contentDetails',playlistId:lease.uploads_playlist_id,maxResults:50,
    fields:'nextPageToken,items(id,snippet(playlistId,channelId,publishedAt,resourceId(kind,videoId)),contentDetails(videoId,videoPublishedAt))'};
  if(lease.provider_cursor)params.pageToken=lease.provider_cursor;
  const response=object(await deps.request('playlistItems',params));const uploads=new Map<string,string|null>();const itemIds=new Set<string>();
  for(const raw of rows(response)){
    const row=object(raw),snippet=object(row.snippet),details=object(row.contentDetails),resource=object(snippet.resourceId);
    const video=id(details.videoId),item=id(row.id);
    if(snippet.playlistId!==lease.uploads_playlist_id||snippet.channelId!==lease.provider_account_id||resource.kind!=='youtube#video'||resource.videoId!==video)throw new MonitorError('identity_conflict');
    if(itemIds.has(item)||uploads.has(video))throw new MonitorError('invalid_response');itemIds.add(item);uploads.set(video,date(details.videoPublishedAt??snippet.publishedAt));
  }
  const details=new Map<string,MetadataItem>();
  if(uploads.size){
    const data=await deps.request('videos',{part:'snippet,contentDetails,status',id:[...uploads.keys()].join(','),maxResults:50,
      fields:'items(id,snippet(channelId,title,publishedAt,defaultAudioLanguage),contentDetails(duration),status(privacyStatus))'});
    for(const raw of rows(data)){
      const row=object(raw),video=id(row.id),snippet=object(row.snippet),content=object(row.contentDetails),status=object(row.status);
      if(!uploads.has(video)||details.has(video)||snippet.channelId!==lease.provider_account_id)throw new MonitorError('identity_conflict');
      details.set(video,{provider_content_id:video,url:'https://www.youtube.com/watch?v='+video,title:text(snippet.title),created_at:date(snippet.publishedAt),duration:duration(content.duration),
        vod_id:null,vod_offset:null,view_count:null,language:snippet.defaultAudioLanguage===null||snippet.defaultAudioLanguage===undefined?null:text(snippet.defaultAudioLanguage,32),availability:status.privacyStatus==='public'?'available':'unavailable'});
    }
  }
  const items=[...uploads].map(([video,created])=>details.get(video)??{provider_content_id:video,url:'https://www.youtube.com/watch?v='+video,title:'',created_at:created,duration:null,vod_id:null,vod_offset:null,view_count:null,language:null,availability:'unavailable' as const});
  if(items.some(item=>item.created_at!==null&&Date.parse(item.created_at)>deps.clock().getTime()))throw new MonitorError('invalid_response');
  const next=nextCursor(response.nextPageToken);if(next!==null&&next===lease.provider_cursor)throw new MonitorError('cursor_cycle');
  return {items,next_cursor:next,complete:next===null,observed_at:deps.clock().toISOString()};
}
