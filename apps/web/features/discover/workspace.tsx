'use client';
import {useCallback,useEffect,useState,type FormEvent} from 'react';
import {ApiError,clearSession,request,session,type Entity} from '../creators/api';
import {IntegrationControls} from '../integrations/controls';
import {CandidateDetails} from './details';
import {ManualSection} from './manual';
import {VideosSection} from './videos';
import {SynchronizationSection} from './synchronization-section';
import {emptyFilters,type CandidateFilters} from './filters';
import {confirmBinding,getCandidates,getConfigurationOptions,getIntegrations,getRuns,getSettings,previewBinding,queueRefresh,setMonitoringPaused} from './api';
import {formatManila,type BindingPreview,type CandidatePage,type Integration,type MonitoringRun,type MonitoringSettings} from './schemas';

type Configuration={creators:Entity[];groups:Entity[];platforms:Entity[];sources:Entity[]};
const noConfiguration:Configuration={creators:[],groups:[],platforms:[],sources:[]};

export default function DiscoveryWorkspace(){
  const [auth,setAuth]=useState<'checking'|'locked'|'ready'>('checking');
  const [token,setToken]=useState('');
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState('');
  const [status,setStatus]=useState('');
  const [version,setVersion]=useState(0);
  const [loading,setLoading]=useState(true);
  const [settings,setSettings]=useState<MonitoringSettings|null>(null);
  const [integrations,setIntegrations]=useState<Integration[]>([]);
  const [configuration,setConfiguration]=useState<Configuration>(noConfiguration);
  const [runs,setRuns]=useState<MonitoringRun[]>([]);
  const [page,setPage]=useState<CandidatePage|null>(null);
  const [draft,setDraft]=useState<CandidateFilters>(emptyFilters);
  const [filters,setFilters]=useState<CandidateFilters>(emptyFilters);
  const [cursor,setCursor]=useState<string|null>(null);
  const [previousCursors,setPreviousCursors]=useState<(string|null)[]>([]);
  const [preview,setPreview]=useState<BindingPreview|null>(null);
  const [manualSelection,setManualSelection]=useState<{key:string;url:string}|null>(null);
  const expired=useCallback(()=>{clearSession();setAuth('locked');},[]);

  useEffect(()=>{
    let alive=true;
    session().then(()=>{if(alive)setAuth('ready');}).catch(err=>{if(alive){setAuth('locked');if(!(err instanceof ApiError)||err.status!==401)setError(err instanceof Error?err.message:'Unable to connect.');}});
    return()=>{alive=false;};
  },[]);
  useEffect(()=>{
    if(auth!=='ready')return;
    let alive=true;
    function failed(err:unknown){if(alive){setError(err instanceof Error?err.message:'A workspace section is unavailable.');if(err instanceof ApiError&&err.status===401)expired();}}
    getSettings().then(next=>{if(alive)setSettings(next);}).catch(err=>{if(alive)setSettings(null);failed(err);});
    getIntegrations().then(next=>{if(alive)setIntegrations(next.items);}).catch(err=>{if(alive)setIntegrations([]);failed(err);});
    getRuns().then(next=>{if(alive)setRuns(next.items);}).catch(err=>{if(alive)setRuns([]);failed(err);});
    for(const kind of ['creators','groups','platforms','sources'] as const){
      getConfigurationOptions(kind).then(items=>{if(alive)setConfiguration(current=>({...current,[kind]:items}));}).catch(failed);
    }
    return()=>{alive=false;};
  },[auth,version,expired]);
  useEffect(()=>{
    if(auth!=='ready')return;
    let alive=true;
    getCandidates(filters,cursor).then(next=>{if(alive){setPage(next);setLoading(false);}}).catch(err=>{if(alive){setPage(null);setError(err instanceof Error?err.message:'Unable to load candidates.');setLoading(false);if(err instanceof ApiError&&err.status===401){clearSession();setAuth('locked');}}});
    return()=>{alive=false;};
  },[auth,filters,cursor,version]);
  async function act(action:()=>Promise<void>){
    setBusy(true);setError('');setStatus('');
    try{await action();}catch(err){setError(err instanceof Error?err.message:'The action could not be completed. Refresh and retry.');if(err instanceof ApiError&&err.status===401){clearSession();setAuth('locked');}}finally{setBusy(false);}
  }
  function reload(){setError('');setLoading(true);setVersion(value=>value+1);}
  function updateFilter<K extends keyof CandidateFilters>(name:K,value:CandidateFilters[K]){setDraft(current=>({...current,[name]:value}));}
  async function unlock(event:FormEvent){event.preventDefault();await act(async()=>{await session(token);setToken('');setAuth('ready');});}
  function applyFilters(event:FormEvent){event.preventDefault();setError('');setPreviousCursors([]);setCursor(null);setPage(null);setLoading(true);setFilters({...draft});}
  function choice(name:'creator_id'|'group_id'|'source_id'|'platform_id',label:string,items:Entity[]){return <label>{label}<select value={draft[name]} onChange={e=>updateFilter(name,e.target.value)}><option value="">All {label.toLowerCase()}</option>{items.map(item=><option key={item.id} value={item.id}>{item.display_name??item.label??item.id}</option>)}</select></label>;}
  return <div className="app-shell discovery-shell"><a className="skip" href="#discovery-workspace">Skip to Discover</a>
    <aside className="sidebar discover-sidebar"><a className="brand" href="/creators"><span className="brand-mark" aria-hidden="true">C</span>ClipIntel</a><p className="eyebrow">LOCAL WORKSPACE</p><nav aria-label="Workspace"><a href="/creators">Creators &amp; sources</a><a href="/discover" aria-current="page">Discover</a></nav><div className="sidebar-foot"><span className="local-dot" aria-hidden="true"/>Local data<p>Asia/Manila · PHP 0 subscriptions</p></div></aside>
    <main id="discovery-workspace"><header className="topbar"><span>Discovery &amp; monitoring</span>{auth==='ready'?<button disabled={busy} onClick={()=>act(async()=>{await request('/session/logout','POST');clearSession();setAuth('locked');setStatus('');})}>Lock workspace</button>:<span className="badge">Private workspace</span>}</header>
      <div className="content">{auth==='checking'?<p role="status">Connecting to your local workspace…</p>:auth==='locked'?<section className="unlock panel"><p className="eyebrow">CLIPINTEL / LOCAL ACCESS</p><h1>Unlock your workspace</h1><p>Use the one-time code in the protected file shown by your local launcher.</p><form onSubmit={unlock}><label>One-time code<input type="password" autoComplete="one-time-code" required value={token} onChange={e=>setToken(e.target.value)}/></label><button className="primary" disabled={busy}>{busy?'Unlocking…':'Unlock workspace'}</button></form><p className="hint">The code expires after five minutes. Restart the launcher if it has expired or was already used.</p>{error?<p className="error-box" role="alert">{error}</p>:null}</section>:<>
        <div className="page-heading"><div><p className="eyebrow">SOURCE INTELLIGENCE</p><h1>Discover</h1><p>Review source links, preliminary evidence and monitoring coverage.</p></div><div className="actions"><button onClick={reload} disabled={busy}>Reload local queue</button><button className="primary" disabled={busy||!settings||settings.paused||(!settings.live_enabled&&!settings.fixture_mode)} onClick={()=>act(async()=>{await queueRefresh();setStatus('Refresh queued. Check monitoring runs for the result.');reload();})}>Check sources</button></div></div>
        <p className="notice">Discovered candidates are links and metadata. No media is acquired or published here. Final review and campaign eligibility remain separate.</p>
        <p className="save-status" role="status">{status}</p>{error?<div className="error-box" role="alert">{error}<p>Previously loaded information may be stale.</p><button onClick={reload} disabled={busy}>Retry connection</button></div>:null}
        <div className="discovery-sections"><ManualSection configuration={configuration} version={version} selection={manualSelection} onAuthExpired={expired}/>
          <SynchronizationSection version={version} onAuthExpired={expired}/>
          {settings?<IntegrationControls settings={settings} integrations={integrations} sources={configuration.sources} platforms={configuration.platforms} busy={busy} preview={preview} onDismiss={()=>setPreview(null)} onPause={()=>act(async()=>{const next=await setMonitoringPaused(!settings.paused,settings.revision);setSettings(next);setStatus(next.paused?'Monitoring paused locally.':'Monitoring resumed; live-readiness gates still apply.');reload();})} onPreview={source=>act(async()=>{setPreview(await previewBinding(source));})} onConfirm={value=>act(async()=>{await confirmBinding(value);setPreview(null);setStatus('Source identity confirmed. Monitoring follows current permission and readiness gates.');reload();})}/>:<p className="hint">Monitoring status unavailable until the local service responds.</p>}
          <VideosSection configuration={configuration} integrations={integrations} paused={settings?.paused??true} version={version} onAuthExpired={expired} onSelect={video=>{setManualSelection({key:crypto.randomUUID(),url:video.url});requestAnimationFrame(()=>document.getElementById('manual-heading')?.scrollIntoView({block:'start',behavior:'instant'}));}}/>
          <section aria-labelledby="queue-heading"><div className="record-top"><div><h2 id="queue-heading">Candidate queue</h2><p className="hint">{page?`${page.total} matching candidates`:'Count unknown until loaded'} · discovery dates use Asia/Manila</p></div></div>
            <form className="panel discovery-filters" onSubmit={applyFilters}><label>Search clips<input value={draft.query} maxLength={120} onChange={e=>updateFilter('query',e.target.value)} placeholder="Title or source text"/></label><details><summary>Filter candidates</summary><div className="discovery-filter-grid">{choice('creator_id','Creators',configuration.creators)}{choice('group_id','Groups',configuration.groups)}{choice('source_id','Sources',configuration.sources)}{choice('platform_id','Platforms',configuration.platforms)}<label>Discovery date<input type="date" value={draft.discovery_date} onChange={e=>updateFilter('discovery_date',e.target.value)}/></label><label>Availability<select value={draft.availability} onChange={e=>updateFilter('availability',e.target.value)}><option value="">Any availability</option><option value="available">Available</option><option value="unknown">Unknown</option><option value="unavailable">Unavailable</option></select></label><label>Minimum duration · seconds<input type="number" min="0" step="any" value={draft.min_duration} onChange={e=>updateFilter('min_duration',e.target.value)}/></label><label>Maximum duration · seconds<input type="number" min="0" step="any" value={draft.max_duration} onChange={e=>updateFilter('max_duration',e.target.value)}/></label><label>Minimum provisional score<input type="number" min="0" max="100" step="any" value={draft.min_score} onChange={e=>updateFilter('min_score',e.target.value)}/></label></div><label className="check"><input type="checkbox" checked={draft.overnight} onChange={e=>updateFilter('overnight',e.target.checked)}/>Overnight discovery window · 00:00–07:00 Asia/Manila</label><p className="hint">Campaign, media and review filters become available with their corresponding workflows.</p></details>
              <div className="toolbar"><label>Sort by<select value={draft.sort} onChange={e=>updateFilter('sort',e.target.value as CandidateFilters['sort'])}><option value="newest">Newest discoveries</option><option value="score">Provisional score</option>{settings?.velocity_permitted?<option value="velocity">Permitted velocity factor</option>:null}</select></label><button type="submit" disabled={busy}>Apply filters</button><button type="button" disabled={busy} onClick={()=>{setDraft(emptyFilters);setFilters(emptyFilters);setCursor(null);setPreviousCursors([]);setPage(null);setLoading(true);setVersion(value=>value+1);}}>Reset filters</button></div>
            </form>
            <div aria-busy={loading||busy}>{loading?<p role="status">Loading candidates…</p>:null}{page?.total===0&&!loading?<div className="empty"><h3>No candidates in this queue</h3><p>Confirm source identities and resolve monitoring prerequisites, or change the filters. This does not establish that the sources contain no new clips.</p></div>:null}{page?.items.map(candidate=><CandidateDetails key={candidate.id} candidate={candidate}/>)}</div>
            {page&&(previousCursors.length>0||page.next_cursor)?<div className="pager"><button disabled={busy||!previousCursors.length} onClick={()=>{setCursor(previousCursors.at(-1)??null);setPreviousCursors(current=>current.slice(0,-1));setLoading(true);}}>Previous page</button><span>Page {previousCursors.length+1}</span><button disabled={busy||!page.next_cursor} onClick={()=>{setPreviousCursors(current=>[...current,cursor]);setCursor(page.next_cursor);setLoading(true);}}>Next page</button></div>:null}
          </section>
          <section className="panel" aria-labelledby="runs-heading"><h2 id="runs-heading">Recent monitoring runs</h2><p className="hint">An empty successful check, a partial check and a failed check are different outcomes.</p>{runs.length?<ul className="discovery-runs">{runs.map(run=><li key={run.id}><div className="record-top"><strong>{run.outcome.replaceAll('_',' ')}</strong>{run.fixture?<span className="badge">Fixture data</span>:null}</div><p>{run.source_label??'Provider account'} · {formatManila(run.started_at)} PHT</p>{run.discovered_count!==undefined?<p>{run.discovered_count} discovered in this run</p>:null}{run.error_code?<p className="error">{run.error_code.replaceAll('_',' ')}</p>:null}{run.coverage?<p className="hint">Coverage: {typeof run.coverage==='string'?run.coverage:'See source coverage details'}</p>:null}</li>)}</ul>:<p className="muted">No monitoring runs recorded in the current view.</p>}</section>
        </div><footer>Stored locally. Provider retention and source permissions apply. Internal ranking does not establish organizer acceptance.</footer>
      </>}</div>
    </main>
  </div>;
}
