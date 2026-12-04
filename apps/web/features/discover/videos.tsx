'use client';
import {useEffect,useState} from 'react';
import {ApiError,type Entity} from '../creators/api';
import {getVideos,getYouTubeRuns,queueYouTubeRefresh,type DiscoveryLinkFilters} from './api';
import {formatKnown,formatManila,safeManualUrl,type DiscoveredVideo,type Integration,type MonitoringRun,type VideoPage} from './schemas';
import type {ManualConfiguration} from './manual';

export function VideoDetails({video,onSelect}:{video:DiscoveredVideo;onSelect:(video:DiscoveredVideo)=>void}){
  const original=safeManualUrl(video.url);
  return <article className="panel discovery-candidate" aria-label={video.title||'YouTube video'}><div className="record-top"><div><p className="eyebrow">YOUTUBE · WHOLE VIDEO</p><h3>{video.title||'Untitled source video'}</h3></div>{video.fixture?<span className="badge">Fixture data</span>:null}</div>
    <p>{video.source_labels.join(' · ')||'YouTube source'}</p><p>Whole video · no highlight selected</p>
    <dl className="discovery-facts"><div><dt>Published · source reported</dt><dd>{formatManila(video.published_at)}</dd></div><div><dt>Duration</dt><dd>{formatKnown(video.duration_seconds,' s')}</dd></div><div><dt>First discovered · Asia/Manila</dt><dd>{formatManila(video.discovered_at)} PHT</dd></div><div><dt>Content type</dt><dd>Unknown</dd></div><div><dt>Live state · source reported</dt><dd>{formatKnown(video.reported_live_state)}</dd></div><div><dt>Availability</dt><dd>{video.availability}</dd></div></dl>
    <div className="actions">{original?<a className="discovery-link" href={original} target="_blank" rel="noopener noreferrer">Original source <span aria-hidden="true">↗</span></a>:null}<button disabled={!original} onClick={()=>onSelect(video)}>Select timestamps</button></div>
    <p className="hint">Metadata from YouTube. Playback opens the original site on your action. Footage acquisition and reuse require separate permission.</p>
  </article>;
}

export function VideosSection({configuration,integrations,paused,version,onSelect,onAuthExpired}:{configuration:ManualConfiguration;integrations:Integration[];paused:boolean;version:number;onSelect:(video:DiscoveredVideo)=>void;onAuthExpired:()=>void}){
  const [page,setPage]=useState<VideoPage|null>(null),[error,setError]=useState(''),[loading,setLoading]=useState(true),[busy,setBusy]=useState(false),[status,setStatus]=useState('');
  const [runs,setRuns]=useState<MonitoringRun[]>([]),[runError,setRunError]=useState(''),[revision,setRevision]=useState(0);
  const [filters,setFilters]=useState<DiscoveryLinkFilters>({}),[source,setSource]=useState(''),[creator,setCreator]=useState(''),[group,setGroup]=useState('');
  const [cursor,setCursor]=useState<string|null>(null),[previous,setPrevious]=useState<(string|null)[]>([]);
  const integration=integrations.find(item=>item.namespace==='youtube');
  const allowed=integration?.status==='ready'||integration?.status==='fixture-ready';
  useEffect(()=>{
    let alive=true;
    getVideos(filters,cursor).then(next=>{if(alive){setPage(next);setError('');setLoading(false);}}).catch(err=>{if(alive){setPage(null);setError(err instanceof Error?err.message:'YouTube metadata is unavailable.');setLoading(false);if(err instanceof ApiError&&err.status===401)onAuthExpired();}});
    return()=>{alive=false;};
  },[filters,cursor,version,revision,onAuthExpired]);
  useEffect(()=>{
    let alive=true;
    getYouTubeRuns().then(next=>{if(alive){setRuns(next.items);setRunError('');}}).catch(err=>{if(alive){setRuns([]);setRunError(err instanceof Error?err.message:'YouTube runs are unavailable.');if(err instanceof ApiError&&err.status===401)onAuthExpired();}});
    return()=>{alive=false;};
  },[version,revision,onAuthExpired]);
  function reload(){setLoading(true);setRevision(value=>value+1);}
  async function refresh(){
    setBusy(true);setStatus('');
    try{await queueYouTubeRefresh();setStatus('YouTube refresh queued. Check coverage and run results.');reload();}
    catch(err){setStatus(err instanceof Error?err.message:'Refresh unavailable.');if(err instanceof ApiError&&err.status===401)onAuthExpired();}
    finally{setBusy(false);}
  }
  function option(item:Entity){return <option key={item.id} value={item.id}>{item.display_name??item.label??item.id}</option>;}
  return <section aria-labelledby="youtube-heading"><div className="record-top"><div><h2 id="youtube-heading">YouTube uploads</h2><p className="hint">Independent channel metadata · {page?`${page.total} matching videos`:'count unavailable'}</p></div><div className="actions"><button disabled={busy} onClick={reload}>Reload YouTube videos</button><button disabled={busy||paused||!allowed} onClick={refresh}>Refresh YouTube sources</button></div></div>
    <p className="hint">YouTube statistics and publication dates do not feed ClipIntel ranking. Uploads polling may not expose every scheduled or live broadcast.</p>
    {!allowed?<p className="notice">YouTube live discovery is blocked until its own private key and policy requirements are ready. Manual links remain available.</p>:null}<p className="save-status" role="status">{status}</p>
    <form className="panel" onSubmit={event=>{event.preventDefault();setFilters({source_id:source,creator_id:creator,group_id:group});setCursor(null);setPrevious([]);setLoading(true);}}><div className="discovery-filter-grid"><label>YouTube source<select value={source} onChange={event=>setSource(event.target.value)}><option value="">All sources</option>{configuration.sources.map(option)}</select></label><label>YouTube creator<select value={creator} onChange={event=>setCreator(event.target.value)}><option value="">All creators</option>{configuration.creators.map(option)}</select></label><label>YouTube group<select value={group} onChange={event=>setGroup(event.target.value)}><option value="">All groups</option>{configuration.groups.map(option)}</select></label></div><button>Filter videos</button></form>
    {loading?<p role="status">Loading YouTube videos…</p>:null}{error?<div className="error-box" role="alert">{error}<button onClick={reload}>Retry YouTube videos</button></div>:null}{page?.total===0&&!loading?<p className="muted">No uploads discovered in this view. This does not establish that the channels have no new videos.</p>:null}
    {page?.items.map(video=><VideoDetails key={video.id} video={video} onSelect={onSelect}/>)}
    {previous.length||page?.next_cursor?<div className="pager"><button disabled={loading||!previous.length} onClick={()=>{setCursor(previous.at(-1)??null);setPrevious(values=>values.slice(0,-1));setLoading(true);}}>Previous video page</button><span>Page {previous.length+1}</span><button disabled={loading||!page?.next_cursor} onClick={()=>{setPrevious(values=>[...values,cursor]);setCursor(page?.next_cursor??null);setLoading(true);}}>Next video page</button></div>:null}
    <details><summary>YouTube monitoring runs</summary>{runError?<p className="hint">{runError}</p>:runs.length?<ul className="discovery-runs">{runs.map(run=><li key={run.id}><strong>{run.outcome}</strong>{run.fixture?<span className="badge">Fixture data</span>:null}<p>{formatManila(run.started_at)} PHT</p>{run.coverage?<p>Coverage: {typeof run.coverage==='string'?run.coverage:'Unknown'}</p>:null}{run.error_code?<p>{run.error_code}</p>:null}</li>)}</ul>:<p className="muted">No YouTube monitoring runs recorded.</p>}</details>
  </section>;
}
