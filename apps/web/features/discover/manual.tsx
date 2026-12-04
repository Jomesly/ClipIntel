'use client';
import {useEffect,useRef,useState,type FormEvent} from 'react';
import {ApiError,type Entity} from '../creators/api';
import {addManualSegment,createManualLink,getManualLinks,updateManualLink,type DiscoveryLinkFilters} from './api';
import {formatManila,parseManualBounds,safeManualUrl,type ManualLink,type ManualPage} from './schemas';

export type ManualConfiguration={creators:Entity[];groups:Entity[];platforms:Entity[];sources:Entity[]};
type Failure=(error:unknown)=>void;
function message(error:unknown){return error instanceof Error?error.message:'The local action failed. Review your input and retry.';}
function selectionLabel(value:ManualLink['selection_state']){return value==='none'?'Link only · no selected highlight':value==='start-only'?'Start-only bookmark':value==='bounded'?'Human-selected segment':'Multiple human selections';}
function label(entity:Entity){return entity.display_name??entity.label??entity.id;}

export function ManualDetails({record}:{record:ManualLink}){
  const original=safeManualUrl(record.url);
  return <div className="discovery-candidate"><div className="record-top"><h3>{record.title||'Manual source link'}</h3>{record.fixture?<span className="badge">Fixture data</span>:<span className="badge">User input</span>}</div>
    {record.notes?<p>{record.notes}</p>:null}<p>{selectionLabel(record.selection_state)}</p>
    <dl className="discovery-facts"><div><dt>First discovered · Asia/Manila</dt><dd>{formatManila(record.discovered_at)} PHT</dd></div><div><dt>Acquisition permission</dt><dd>{record.acquisition_status}</dd></div><div><dt>Reuse permission</dt><dd>{record.usage_status}</dd></div><div><dt>Priority</dt><dd>{record.priority}</dd></div></dl>
    {record.segments.length?<ul className="history">{record.segments.map(segment=><li key={segment.id}>{segment.start_ms/1000} s{segment.end_ms===null?' · end not selected':` – ${segment.end_ms/1000} s`} · {segment.selection_method==='user-url'?'Timestamp from user link':'Human selection'}</li>)}</ul>:null}
    {original?<a className="discovery-link" href={original} target="_blank" rel="noopener noreferrer">Original source <span aria-hidden="true">↗</span></a>:<p className="hint">Original link is unavailable for safe opening.</p>}
    <p className="hint">Link-only record. Footage access, campaign eligibility and final review remain separate.</p>
  </div>;
}

function Associations({name,items,values,onChange}:{name:string;items:Entity[];values:string[];onChange:(ids:string[])=>void}){
  return <label>{name}<select multiple value={values} onChange={event=>onChange([...event.currentTarget.selectedOptions].map(option=>option.value))}>{items.map(entity=><option key={entity.id} value={entity.id}>{label(entity)}</option>)}</select><span className="hint">Optional · select one or more.</span></label>;
}

function ManualForm({configuration,record,initialUrl='',onSaved,onFailure}:{configuration:ManualConfiguration;record?:ManualLink;initialUrl?:string;onSaved:()=>void;onFailure:Failure}){
  const [url,setUrl]=useState(record?.url??initialUrl),[title,setTitle]=useState(record?.title??''),[notes,setNotes]=useState(record?.notes??'');
  const [platform,setPlatform]=useState(record?.platform_id??''),[source,setSource]=useState(record?.source_id??'');
  const [creators,setCreators]=useState(record?.creator_ids??[]),[groups,setGroups]=useState(record?.group_ids??[]);
  const [priority,setPriority]=useState(record?.priority??'normal'),[start,setStart]=useState(''),[end,setEnd]=useState('');
  const [busy,setBusy]=useState(false),[error,setError]=useState(''),[status,setStatus]=useState('');
  const operation=useRef<{signature:string;key:string}|null>(null);
  async function submit(event:FormEvent){
    event.preventDefault();setBusy(true);setError('');setStatus('');
    try{
      const bounds=record?{}:parseManualBounds(start,end);
      const data={url,title,notes,platform_id:platform||null,source_id:source||null,creator_ids:creators,group_ids:groups,priority,...bounds};
      const signature=JSON.stringify(data);
      if(!operation.current||operation.current.signature!==signature)operation.current={signature,key:crypto.randomUUID()};
      if(record)await updateManualLink(record.id,data,record.revision);else await createManualLink(data,operation.current.key);
      setStatus(record?'Link changes saved locally.':'Manual link saved locally. Media has not been acquired.');
      operation.current=null;
      if(!record){setUrl('');setTitle('');setNotes('');setStart('');setEnd('');}
      onSaved();
    }catch(err){setError(message(err));onFailure(err);}finally{setBusy(false);}
  }
  return <form aria-label={record?'Edit manual link details':'Add manual link'} onSubmit={submit} aria-busy={busy}>
    <div className="discovery-filter-grid"><label>Source link<input type="url" required maxLength={2048} value={url} onChange={event=>setUrl(event.target.value)} autoComplete="off"/></label><label>Your title<input maxLength={500} value={title} onChange={event=>setTitle(event.target.value)}/></label></div>
    <label>Your notes<textarea maxLength={4000} value={notes} onChange={event=>setNotes(event.target.value)}/></label>
    {!record?<div className="discovery-filter-grid"><label>Start timestamp (seconds)<input type="number" min="0" step="0.001" value={start} onChange={event=>setStart(event.target.value)} placeholder="Optional · 0 is valid"/></label><label>End timestamp (seconds)<input type="number" min="0" step="0.001" value={end} onChange={event=>setEnd(event.target.value)} placeholder="Optional · later than start"/></label></div>:null}
    <p className="hint">No timestamps keeps a link. Start only saves a bookmark. Enter both bounds for a selected segment.</p>
    <details><summary>Creator, group and source associations</summary><div className="discovery-filter-grid">
      <label>Configured platform<select value={platform} onChange={event=>{setPlatform(event.target.value);setSource('');}}><option value="">Unassigned platform</option>{configuration.platforms.map(item=><option key={item.id} value={item.id}>{label(item)}</option>)}</select></label>
      <label>Configured source<select value={source} onChange={event=>{const next=configuration.sources.find(item=>item.id===event.target.value);setSource(event.target.value);if(next?.platform_id)setPlatform(next.platform_id);}}><option value="">Unassigned source</option>{configuration.sources.filter(item=>!platform||item.platform_id===platform).map(item=><option key={item.id} value={item.id}>{label(item)}</option>)}</select></label>
      <Associations name="Linked creators" items={configuration.creators} values={creators} onChange={setCreators}/><Associations name="Linked groups" items={configuration.groups} values={groups} onChange={setGroups}/>
      <label>Manual priority<select value={priority} onChange={event=>setPriority(event.target.value as typeof priority)}><option value="normal">Normal</option><option value="high">High</option><option value="low">Low</option></select></label>
    </div></details>
    {error?<p className="error-box" role="alert">{error}</p>:null}<p className="save-status" role="status">{status}</p>
    <button className="primary" disabled={busy}>{busy?'Saving…':record?'Save link changes':'Save manual link'}</button>
  </form>;
}

function ManualCard({record,configuration,onSaved,onFailure}:{record:ManualLink;configuration:ManualConfiguration;onSaved:()=>void;onFailure:Failure}){
  const [start,setStart]=useState(''),[end,setEnd]=useState(''),[busy,setBusy]=useState(false),[error,setError]=useState(''),[status,setStatus]=useState('');
  const operation=useRef<{signature:string;key:string}|null>(null);
  async function select(event:FormEvent){
    event.preventDefault();setBusy(true);setError('');setStatus('');
    try{
      const bounds=parseManualBounds(start,end);
      if(bounds.start_ms===undefined)throw new Error('Enter a start timestamp for the new selection.');
      const data={expected_link_revision:record.revision,start_ms:bounds.start_ms,...(bounds.end_ms!==undefined?{end_ms:bounds.end_ms}:{})};
      const signature=JSON.stringify(data);
      if(!operation.current||operation.current.signature!==signature)operation.current={signature,key:crypto.randomUUID()};
      await addManualSegment(record.id,data,operation.current.key);
      setStart('');setEnd('');operation.current=null;setStatus('Timestamp selection saved locally.');onSaved();
    }catch(err){setError(message(err));onFailure(err);}finally{setBusy(false);}
  }
  return <article className="panel" aria-label={record.title||record.url}>
    <ManualDetails record={record}/>
    <details><summary>Add timestamp selection</summary><form aria-label="Add timestamp selection" onSubmit={select}>
      <div className="discovery-filter-grid"><label>Start timestamp (seconds)<input type="number" min="0" step="0.001" value={start} required onChange={event=>setStart(event.target.value)}/></label><label>End timestamp (seconds)<input type="number" min="0" step="0.001" value={end} onChange={event=>setEnd(event.target.value)}/></label></div>
      <button disabled={busy}>{busy?'Saving selection…':'Save timestamp selection'}</button>
    </form>{error?<p className="error-box" role="alert">{error}</p>:null}<p className="save-status" role="status">{status}</p></details>
    <details><summary>Edit link details</summary><ManualForm key={record.revision} configuration={configuration} record={record} onSaved={onSaved} onFailure={onFailure}/></details>
  </article>;
}

export function ManualSection({configuration,version,selection,onAuthExpired}:{configuration:ManualConfiguration;version:number;selection:{key:string;url:string}|null;onAuthExpired:()=>void}){
  const [page,setPage]=useState<ManualPage|null>(null),[error,setError]=useState(''),[loading,setLoading]=useState(true),[revision,setRevision]=useState(0);
  const [filters,setFilters]=useState<DiscoveryLinkFilters>({}),[source,setSource]=useState(''),[creator,setCreator]=useState(''),[group,setGroup]=useState('');
  const [cursor,setCursor]=useState<string|null>(null),[previous,setPrevious]=useState<(string|null)[]>([]);
  useEffect(()=>{
    let alive=true;
    getManualLinks(filters,cursor).then(next=>{if(alive){setPage(next);setError('');setLoading(false);}}).catch(err=>{if(alive){setError(message(err));setLoading(false);if(err instanceof ApiError&&err.status===401)onAuthExpired();}});
    return()=>{alive=false;};
  },[filters,cursor,revision,version,onAuthExpired]);
  function refresh(){setLoading(true);setRevision(value=>value+1);}
  function failure(err:unknown){if(err instanceof ApiError&&err.status===401)onAuthExpired();}
  return <section aria-labelledby="manual-heading"><div className="record-top"><h2 id="manual-heading">Manual links &amp; selections</h2><button onClick={refresh}>Reload manual links</button></div>
    <p className="hint">Works without Twitch or YouTube credentials. Paste public links and select moments yourself. Local video import becomes available with the media workflow.</p>
    <div className="panel"><ManualForm key={selection?.key??'manual-intake'} initialUrl={selection?.url??''} configuration={configuration} onSaved={refresh} onFailure={failure}/></div>
    <form className="panel" aria-label="Filter manual links" onSubmit={event=>{event.preventDefault();setFilters({source_id:source,creator_id:creator,group_id:group});setCursor(null);setPrevious([]);setLoading(true);}}><div className="discovery-filter-grid">
      <label>Manual source<select value={source} onChange={event=>setSource(event.target.value)}><option value="">All sources</option>{configuration.sources.map(item=><option key={item.id} value={item.id}>{label(item)}</option>)}</select></label>
      <label>Manual creator<select value={creator} onChange={event=>setCreator(event.target.value)}><option value="">All creators</option>{configuration.creators.map(item=><option key={item.id} value={item.id}>{label(item)}</option>)}</select></label>
      <label>Manual group<select value={group} onChange={event=>setGroup(event.target.value)}><option value="">All groups</option>{configuration.groups.map(item=><option key={item.id} value={item.id}>{label(item)}</option>)}</select></label>
    </div><button>Filter manual links</button></form>
    <h3>Saved manual links</h3><p className="hint">{page?`${page.total} saved manual links`:'Count unknown until loaded'}</p>
    {loading?<p role="status">Loading manual links…</p>:null}{error?<div role="alert" className="error-box">{error}<p>Previously loaded manual input may be stale.</p><button onClick={refresh}>Retry manual links</button></div>:null}
    {page?.items.map(record=><ManualCard key={record.id} record={record} configuration={configuration} onSaved={refresh} onFailure={failure}/>)}
    {page?.total===0&&!loading?<p className="muted">No saved links in this view. Add a source link above to begin.</p>:null}
    {previous.length||page?.next_cursor?<div className="pager"><button disabled={loading||!previous.length} onClick={()=>{setCursor(previous.at(-1)??null);setPrevious(values=>values.slice(0,-1));setLoading(true);}}>Previous manual page</button><span>Page {previous.length+1}</span><button disabled={loading||!page?.next_cursor} onClick={()=>{setPrevious(values=>[...values,cursor]);setCursor(page?.next_cursor??null);setLoading(true);}}>Next manual page</button></div>:null}
  </section>;
}
