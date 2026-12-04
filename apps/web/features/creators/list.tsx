'use client';
import {useEffect,useState} from 'react';
import {listing,request,type Entity,type Page} from './api';
import {PermissionForm} from './forms';
import type {Kind} from './schemas';

export function SourceLinks({entity,kind,version,onChange,onAdd}:{entity:Entity;kind:'creators'|'groups';version:number;onChange:()=>void;onAdd:()=>void}){
  const [open,setOpen]=useState(false);
  const [offset,setOffset]=useState(0);
  const [data,setData]=useState<Page|null>(null);
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  useEffect(()=>{
    if(!open)return;
    let alive=true;
    listing('sources','',offset,`&${kind==='creators'?'creator_id':'group_id'}=${entity.id}`).then(value=>{if(alive){setData(value);setError('');}}).catch(err=>{if(alive)setError(err.message);});
    return()=>{alive=false;};
  },[open,kind,entity.id,offset,version]);
  async function detach(source:Entity){
    setBusy(true);
    try{await request(`/sources/${source.id}/associations`,'PATCH',{expected_revision:source.revision,kind:kind==='creators'?'creator':'group',target_id:entity.id,detach:true});onChange();}
    catch(err){setError(err instanceof Error?err.message:'Could not detach.');}finally{setBusy(false);}
  }
  return <details onToggle={e=>setOpen(e.currentTarget.open)}><summary>Source links{data?' · '+data.total:''}</summary>
    {open&&!data?<p>Loading source links…</p>:null}{error?<p role="alert" className="error">{error}</p>:null}
    {data?.items.map(source=><div className="source-link" key={source.id}><div><strong>{source.label}</strong><p className="muted">{source.url}</p></div><button disabled={busy} onClick={()=>detach(source)} aria-label={'Detach '+source.label}>Detach</button></div>)}
    {data?.total===0?<p className="muted">No source links yet.</p>:null}
    <div className="actions"><button onClick={onAdd}>Add another source link</button>{offset>0?<button onClick={()=>setOffset(Math.max(0,offset-50))}>Previous links</button>:null}{data&&offset+50<data.total?<button onClick={()=>setOffset(offset+50)}>Next links</button>:null}</div>
  </details>;
}

export function EntityCard({entity,kind,version,onEdit,onState,onChange,onAddSource,onError}:{entity:Entity;kind:Kind;version:number;onEdit:()=>void;onState:(state:string)=>void;onChange:()=>void;onAddSource:()=>void;onError:(message:string)=>void}){
  const [history,setHistory]=useState<{action:string;created_at:string;revision:number}[]|null>(null);
  const state=entity.deactivated_at?'Deactivated':entity.active?'Enabled':'Paused';
  async function historyClick(){
    if(history){setHistory(null);return;}
    try{setHistory(await request(`/${kind}/${entity.id}/history`));}catch(err){onError(err instanceof Error?err.message:'Could not load history.');}
  }
  return <article className="record">
    <div className="record-top"><div className="identity"><span className="avatar" aria-hidden="true">{(entity.display_name??entity.label??'?').slice(0,2).toUpperCase()}</span><div><h2>{entity.display_name??entity.label}</h2><p className="muted">{kind==='creators'&&entity.primary_storage_group_id?<>Folder: <RecordName kind="groups" id={String(entity.primary_storage_group_id)} folder/></>:entity.storage_label?'Folder: '+entity.storage_label:kind==='sources'?entity.url:'Configurable source platform'}</p></div></div><span className={'badge '+(state==='Enabled'?'enabled':'')}>{state}</span></div>
    {kind==='creators'?<p className="metadata">{String(entity.priority)} priority <span>·</span> {entity.group_ids?.length?entity.group_ids.length+' group membership'+(entity.group_ids.length>1?'s':''):'Independent creator'} <span>·</span> {String(entity.language)}</p>:null}
    {entity.capability?<span className="badge">{entity.capability}</span>:null}
    {kind==='sources'?<div className="metadata"><p>Acquisition: {entity.permissions?.acquisition} · Usage: {entity.permissions?.usage}</p><p>{entity.effective_enabled?'Enabled for future monitoring':'Monitoring preference paused'} · No adapter connected</p><p>{entity.creator_ids?.length??0} creators · {entity.group_ids?.length??0} groups · Last check: never</p></div>:null}
    <div className="actions"><button onClick={onEdit}>Edit</button><button onClick={()=>onState(entity.active?'paused':'active')}>{entity.active?'Pause':'Resume'}</button><button onClick={()=>onState(entity.deactivated_at?'active':'deactivated')}>{entity.deactivated_at?'Reactivate':'Deactivate'}</button><button onClick={historyClick} aria-expanded={!!history}>History</button></div>
    {history?<ol className="history">{history.map(item=><li key={item.revision}><strong>{item.action}</strong> · revision {item.revision} · {new Date(item.created_at).toLocaleString('en-PH',{timeZone:'Asia/Manila'})}</li>)}</ol>:null}
    {kind==='creators'||kind==='groups'?<SourceLinks kind={kind} entity={entity} version={version} onChange={onChange} onAdd={onAddSource}/>:null}
    {kind==='sources'?<PermissionForm source={entity} onSaved={onChange}/>:null}
    {kind==='creators'&&entity.memberships?.length?<details><summary>Membership controls</summary>{entity.memberships.map(link=><div className="source-link" key={link.id}><span>Group <RecordName kind="groups" id={link.group_id}/></span><button onClick={async()=>{try{await request(`/creators/${entity.id}/memberships`,'PATCH',{group_id:link.group_id,active:!link.active,expected_revision:entity.revision});onChange();}catch(err){onError(err instanceof Error?err.message:'Membership changed. Reload.');}}}>{link.active?'Pause membership':'Resume membership'}</button></div>)}</details>:null}
    {kind==='sources'&&entity.associations?.length?<details><summary>Association controls</summary>{entity.associations.map(link=><div className="source-link" key={link.id}><span>{link.kind}: <RecordName kind={link.kind==='creator'?'creators':'groups'} id={link.target_id}/></span><button onClick={async()=>{try{await request(`/sources/${entity.id}/associations`,'PATCH',{kind:link.kind,target_id:link.target_id,active:!link.active,expected_revision:entity.revision});onChange();}catch(err){onError(err instanceof Error?err.message:'Association changed. Reload.');}}}>{link.active?'Pause link':'Resume link'}</button></div>)}</details>:null}
  </article>;
}

export function RecordName({kind,id,folder=false}:{kind:Kind;id:string;folder?:boolean}){
  const [name,setName]=useState('Loading…');
  useEffect(()=>{let alive=true;request<Entity>(`/${kind}/${id}`).then(row=>{if(alive)setName((folder?row.storage_label:row.display_name??row.label)??'Unnamed');}).catch(()=>{if(alive)setName('Unavailable record');});return()=>{alive=false;};},[kind,id,folder]);
  return <>{name}</>;
}
