'use client';
import {useEffect,useRef,useState,type FormEvent} from 'react';
import {ApiError,clearSession,listing,request,session,type Entity,type Page} from './api';
import {EntityForm,singular} from './forms';
import {EntityCard} from './list';
import {Transfer} from './transfer';
import type {Kind} from './schemas';

const titles:Record<Kind,string>={creators:'Creators',groups:'Groups',platforms:'Platforms',sources:'Sources'};
const descriptions:Record<Kind,string>={creators:'Manage people, group memberships and their source accounts.',groups:'Organize shared sources and stable storage destinations.',platforms:'Register the platforms your sources belong to.',sources:'Manage individual accounts, shared links and permission evidence.'};
export default function Workspace(){
  const [auth,setAuth]=useState<'checking'|'locked'|'ready'>('checking');
  const [kind,setKind]=useState<Kind|'transfer'>('creators');
  const [data,setData]=useState<Page|null>(null);
  const [search,setSearch]=useState('');
  const [query,setQuery]=useState('');
  const [offset,setOffset]=useState(0);
  const [version,setVersion]=useState(0);
  const [loading,setLoading]=useState(true);
  const [editing,setEditing]=useState<{kind:Kind;record?:Partial<Entity>}|null>(null);
  const [error,setError]=useState('');
  const [status,setStatus]=useState('');
  const [token,setToken]=useState('');
  const [busy,setBusy]=useState(false);
  const title=useRef<HTMLHeadingElement>(null);
  useEffect(()=>{let alive=true;session().then(()=>{if(alive)setAuth('ready');}).catch(err=>{if(alive){setAuth('locked');if(!(err instanceof ApiError)||err.status!==401)setError(err.message);}});return()=>{alive=false;};},[]);
  useEffect(()=>{
    if(auth!=='ready'||kind==='transfer')return;
    let alive=true;
    listing(kind,query,offset).then(value=>{if(alive){setData(value);setLoading(false);setError('');}}).catch(err=>{if(alive){setError(err.message);setLoading(false);if(err instanceof ApiError&&err.status===401){clearSession();setAuth('locked');}}});
    return()=>{alive=false;};
  },[auth,kind,query,offset,version]);
  function refresh(){setLoading(true);setVersion(v=>v+1);}
  function changed(){setEditing(null);setStatus('Saved locally.');refresh();requestAnimationFrame(()=>title.current?.focus());}
  function navigate(next:Kind|'transfer'){setKind(next);setOffset(0);setSearch('');setQuery('');setEditing(null);setData(null);setLoading(true);setError('');setStatus('');}
  async function unlock(e:FormEvent){e.preventDefault();setBusy(true);setError('');try{await session(token);setToken('');setAuth('ready');}catch(err){setError(err instanceof Error?err.message:'Unable to unlock.');}finally{setBusy(false);}}
  async function state(row:Entity,state:string){
    if(kind==='transfer')return;setBusy(true);setError('');
    try{await request(`/${kind}/${row.id}/state`,'PATCH',{expected_revision:row.revision,state});setStatus(state==='deactivated'?'Deactivated. History and shared links are retained.':'Saved locally.');refresh();}
    catch(err){setError(err instanceof Error?err.message:'The record changed. Refresh and review.');}finally{setBusy(false);}
  }
  return <div className="app-shell"><a className="skip" href="#workspace">Skip to workspace</a>
    <aside className="sidebar"><a className="brand" href="/creators"><span className="brand-mark" aria-hidden="true">C</span>ClipIntel</a><p className="eyebrow">LOCAL WORKSPACE</p>
      <nav aria-label="Management">{(Object.keys(titles) as Kind[]).map(key=><button key={key} disabled={auth!=='ready'} aria-current={kind===key?'page':undefined} onClick={()=>navigate(key)}>{titles[key]}</button>)}<button disabled={auth!=='ready'} aria-current={kind==='transfer'?'page':undefined} onClick={()=>navigate('transfer')}>Import &amp; export</button><a href="/discover">Discover</a><a href="/library">Library &amp; review</a></nav>
      <div className="sidebar-foot"><span className="local-dot" aria-hidden="true"/> Local data<p>Asia/Manila · PHP 0 subscriptions</p></div>
    </aside>
    <main id="workspace"><header className="topbar"><span>Creator &amp; source management</span>{auth==='ready'?<button onClick={async()=>{try{await request('/session/logout','POST');clearSession();setAuth('locked');setStatus('');}catch(err){setError(err instanceof Error?err.message:'Could not sign out.');}}}>Lock workspace</button>:<span className="badge">Private workspace</span>}</header>
      <div className="content">
        {auth==='checking'?<p role="status">Connecting to your local workspace…</p>:auth==='locked'?<section className="unlock panel"><p className="eyebrow">CLIPINTEL / LOCAL ACCESS</p><h1>Unlock your workspace</h1><p>Use the one-time code in the protected file shown by your local launcher. The code expires after five minutes.</p><form onSubmit={unlock}><label>One-time code<input type="password" autoComplete="one-time-code" value={token} onChange={e=>setToken(e.target.value)} required/></label><button className="primary" disabled={busy}>{busy?'Unlocking…':'Unlock workspace'}</button></form><p className="muted">Restart the local launcher if your code has expired or was already used.</p>{error?<p role="alert" className="error-box">{error}</p>:null}</section>:
        <><div className="page-heading"><div><p className="eyebrow">CONFIGURATION</p><h1 ref={title} tabIndex={-1}>{kind==='transfer'?'Import & export':titles[kind]}</h1><p>{kind==='transfer'?'Keep a portable copy of your configuration.':descriptions[kind]}</p></div><div className="actions"><button onClick={refresh} disabled={busy}>Refresh</button>{kind!=='transfer'?<button className="primary" onClick={()=>setEditing({kind})}>Add {singular[kind]}</button>:null}</div></div>
        <p className="notice">Manage configuration here. Open <a href="/discover">Discover</a> for metadata monitoring and integration readiness. Media acquisition, transcription, rendering, campaign evaluation and overnight cloud monitoring are still pending. Live discovery requires approved source accounts, credentials and provider permissions.</p>
        <p role="status" className="save-status">{status}</p>{error?<div role="alert" className="error-box">{error} <button onClick={refresh}>Retry</button></div>:null}
        {kind==='transfer'?<Transfer onStatus={setStatus}/>:<div className={'workspace-grid '+(editing?'with-editor':'')}><section aria-label={`${titles[kind]} list`}>
          <form className="toolbar" onSubmit={e=>{e.preventDefault();setQuery(search);setOffset(0);setLoading(true);setVersion(v=>v+1);}}><label className="sr-only" htmlFor="search">Search {kind}</label><input id="search" placeholder={`Search ${kind} by name`} value={search} onChange={e=>setSearch(e.target.value)}/><button type="submit">Search</button><span className="muted">{data?.total??'—'} records</span></form>
          {loading?<p aria-live="polite">Loading {kind}…</p>:null}
          {data?.total===0&&!loading?<div className="empty"><span className="empty-mark" aria-hidden="true">+</span><h2>No {kind} yet.</h2><p>Add your first {singular[kind]} to start organizing your workspace.</p></div>:null}
          <div aria-busy={loading||busy}>{data?.items.map(row=><EntityCard key={row.id} entity={row} kind={kind} version={version} onEdit={()=>setEditing({kind,record:row})} onState={value=>state(row,value)} onChange={changed} onAddSource={()=>setEditing({kind:'sources',record:kind==='creators'?{creator_ids:[row.id]}:{group_ids:[row.id]}})} onError={setError}/>)}</div>
          {data&&data.total>50?<div className="pager"><button disabled={!offset} onClick={()=>{setOffset(Math.max(0,offset-50));setLoading(true);}}>Previous</button><span>{offset+1}–{Math.min(offset+50,data.total)} of {data.total}</span><button disabled={offset+50>=data.total} onClick={()=>{setOffset(offset+50);setLoading(true);}}>Next</button></div>:null}
        </section>{editing?<EntityForm key={editing.kind+(editing.record?.id??'new')} kind={editing.kind} record={editing.record} onSaved={changed} onCancel={()=>{setEditing(null);requestAnimationFrame(()=>title.current?.focus());}}/>:null}</div>}
        <footer>Changes are stored on this PC. Future media folders use stable labels and Asia/Manila discovery dates.</footer></>}
      </div>
    </main>
  </div>;
}
