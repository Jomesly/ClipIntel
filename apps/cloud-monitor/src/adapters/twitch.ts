/** Optional official Twitch clips adapter. No media acquisition endpoint. */
import { date,id,MonitorError,nextCursor,number,object,text } from '../models';
import type { AccountLease,AdapterDependencies,DiscoveryPage,MetadataItem } from '../models';

function clip(row:unknown,lease:AccountLease):MetadataItem {
  const data=object(row),providerId=id(data.id),account=id(data.broadcaster_id);
  if(!/^\d{1,30}$/.test(account)||account!==lease.provider_account_id)throw new MonitorError('identity_conflict');
  const vod=data.video_id===null||data.video_id===undefined||data.video_id===''?null:id(data.video_id);
  return {provider_content_id:providerId,url:'https://clips.twitch.tv/'+providerId,title:text(data.title),created_at:date(data.created_at),
    duration:number(data.duration),vod_id:vod,vod_offset:number(data.vod_offset),language:data.language===null||data.language===undefined?null:text(data.language,32),
    view_count:lease.metrics_permitted?number(data.view_count,true):null,availability:'available'};
}
export async function discoverPage(lease:AccountLease,deps:AdapterDependencies):Promise<DiscoveryPage>{
  if(!/^\d{1,30}$/.test(lease.provider_account_id)||!lease.window_start||!lease.window_end||Date.parse(lease.window_start)>=Date.parse(lease.window_end)||Date.parse(lease.window_start)%60000!==0||Date.parse(lease.window_end)%60000!==0)throw new MonitorError('invalid_window');
  const params:Record<string,string|number>={broadcaster_id:lease.provider_account_id,started_at:lease.window_start,ended_at:lease.window_end,first:100};
  if(lease.provider_cursor)params.after=lease.provider_cursor;
  const data=object(await deps.request('clips',params));if(!Array.isArray(data.data)||data.data.length>100)throw new MonitorError('invalid_response');
  const pagination=object(data.pagination??{}),next=nextCursor(pagination.cursor);
  if(next!==null&&next===lease.provider_cursor)throw new MonitorError('cursor_cycle');
  const items=data.data.map(row=>clip(row,lease));
  if(items.some(item=>item.created_at!==null&&Date.parse(item.created_at)>deps.clock().getTime()))throw new MonitorError('invalid_response');
  return {items,next_cursor:next,complete:next===null,observed_at:deps.clock().toISOString()};
}
