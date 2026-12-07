'use client';
import {useCallback,useEffect,useState,type FormEvent} from 'react';
import {ApiError,clearSession,request,session} from '../creators/api';
import {cancelMediaJob,getFinalFiles,getImportFiles,getLocalProfiles,getMedia,getMediaJob,getMediaStatus,importLocal,saveReview,validateFinalFile} from './api';
import type {MediaItem,MediaReadiness,MediaReview} from './schemas';

function readinessLabel(value:MediaReadiness){
  const labels:Record<MediaReadiness['state'],string>={unknown:'Storage not configured',paused:'Media work paused',offline:'Local media unavailable',reentry_required:'Permission check needed',partial:'Some media work needs attention',failed:'Media service failed',ready:'Local media ready'};
  return labels[value.state];
}

function ImportPanel({profiles,onSaved,onError,onStatus}:{profiles:{id:string;label:string;authorization:Record<string,unknown>|null;authorization_state:string}[];onSaved:()=>void;onError:(message:string)=>void;onStatus:(message:string)=>void}){
  const [profileId,setProfileId]=useState('');
  const [files,setFiles]=useState<{file_token:string;name:string;byte_size:number;origin:'user'|'fixture'}[]>([]);
  const [fileToken,setFileToken]=useState('');
  const [startMs,setStartMs]=useState('0');
  const [endMs,setEndMs]=useState('10000');
  const [loadedProfileId,setLoadedProfileId]=useState('');
  const [submitting,setSubmitting]=useState(false);
  const [job,setJob]=useState<{job_id:string;state:string;revision:number}|null>(null);
  const [busyCancel,setBusyCancel]=useState(false);
  const selectedProfileId=profileId||profiles[0]?.id||'';
  const profile=profiles.find(value=>value.id===selectedProfileId);
  const loading=Boolean(selectedProfileId)&&loadedProfileId!==selectedProfileId;
  useEffect(()=>{
    if(!selectedProfileId)return;let alive=true;
    getImportFiles(selectedProfileId).then(result=>{if(!alive)return;setFiles(result.items);setFileToken(result.items[0]?.file_token??'');setLoadedProfileId(selectedProfileId);}).catch(problem=>{if(alive){setFiles([]);setLoadedProfileId(selectedProfileId);onError(problem instanceof Error?problem.message:'Local import files could not be listed.');}});
    return()=>{alive=false;};
  },[selectedProfileId,onError]);
  useEffect(()=>{
    if(!job||!['queued','running','cancel_requested'].includes(job.state))return;
    let alive=true;
    const timer=window.setInterval(()=>{getMediaJob(job.job_id).then(next=>{if(alive){setJob(next);if(next.state==='succeeded'){onStatus('Import and draft cut completed. The clip is in Verify.');onSaved();}else if(next.state==='failed'||next.state==='cancelled'){onStatus(`Import ${next.state}. Check the job details before retrying.`);onSaved();}}}).catch(problem=>{if(alive)onError(problem instanceof Error?problem.message:'Job status is unavailable.');});},1200);
    return()=>{alive=false;window.clearInterval(timer);};
  },[job,onSaved,onError,onStatus]);
  async function submit(event:FormEvent){
    event.preventDefault();if(!profile?.authorization||!fileToken)return;
    const start=Number(startMs),end=Number(endMs);
    if(!Number.isSafeInteger(start)||!Number.isSafeInteger(end)||start<0||end<=start){onError('Enter a valid start and end time in milliseconds.');return;}
    setSubmitting(true);onError('');
    try{const result=await importLocal(fileToken,crypto.randomUUID(),profile.authorization,{start_ms:start,end_ms:end});setJob({...result,revision:1});onStatus('Import queued. The original file stays in its authorized folder.');}
    catch(problem){onError(problem instanceof Error?problem.message:'Import could not be queued.');}
    finally{setSubmitting(false);}
  }
  async function cancel(){if(!job)return;setBusyCancel(true);try{setJob(await cancelMediaJob(job.job_id,job.revision));onStatus('Cancellation requested. The job will stop at its next safe checkpoint.');}catch(problem){onError(problem instanceof Error?problem.message:'Job cancellation failed. Refresh the job status.');}finally{setBusyCancel(false);}}
  return <section className="panel media-import" aria-labelledby="import-heading"><h2 id="import-heading">Import a local clip</h2><p>Files are listed only inside an authorized local import profile. Rights are checked again before any copy.</p>
    {!profiles.length?<p className="hint">No local import profile is configured. Add one with verified acquisition and usage evidence before importing.</p>:<form onSubmit={submit} className="media-import-form">
      <label>Import profile<select value={selectedProfileId} onChange={event=>setProfileId(event.target.value)}>{profiles.map(value=><option key={value.id} value={value.id}>{value.label} · {value.authorization_state.replaceAll('_',' ')}</option>)}</select></label>
      {profile?.authorization_state!=='ready'?<p className="hint">This profile cannot import until both current acquisition and usage permissions pass.</p>:null}
      <label>Local video file<select value={fileToken} onChange={event=>setFileToken(event.target.value)} disabled={loading||!files.length}>{files.map(value=><option key={value.file_token} value={value.file_token}>{value.name} · {Math.ceil(value.byte_size/1_000_000)} MB</option>)}</select></label>
      <div className="media-fields"><label>Start time · ms<input type="number" min="0" step="1" value={startMs} onChange={event=>setStartMs(event.target.value)}/></label><label>End time · ms<input type="number" min="1" step="1" value={endMs} onChange={event=>setEndMs(event.target.value)}/></label></div>
      <div className="actions"><button className="primary" disabled={submitting||loading||!fileToken||profile?.authorization_state!=='ready'}>{submitting?'Queueing import…':'Import and cut draft'}</button></div>
      {loading?<p role="status">Checking the authorized import folder…</p>:files.length===0?<p className="hint">No supported video files were found in the selected folder.</p>:null}
    </form>}
    {job?<div className="media-job" role="status"><strong>Import job</strong><span>{job.state.replaceAll('_',' ')}</span><code>{job.job_id}</code>{['queued','running'].includes(job.state)?<button type="button" disabled={busyCancel} onClick={()=>void cancel()}>{busyCancel?'Requesting cancellation…':'Cancel job'}</button>:null}</div>:null}
  </section>;
}

function ClipReview({item,busy,onSaved,onError,onStatus}:{item:MediaItem;busy:boolean;onSaved:()=>void;onError:(message:string)=>void;onStatus:(message:string)=>void}){
  const [watched,setWatched]=useState(item.review?.watched??false);
  const [context,setContext]=useState(item.review?.context_checked??false);
  const [captions,setCaptions]=useState(item.review?.captions_checked??false);
  const [crop,setCrop]=useState<'preserve_source'|'center_9_16'>(item.review?.crop_preset==='center_9_16'?'center_9_16':'preserve_source');
  const [quality,setQuality]=useState<'good'|'needs_work'|'unusable'|'unknown'>(item.review?.quality==='good'||item.review?.quality==='needs_work'||item.review?.quality==='unusable'?item.review.quality:'unknown');
  const [reasons,setReasons]=useState(item.review?.reasons.join(', ')??'');
  const [saving,setSaving]=useState(false);
  const [finalFiles,setFinalFiles]=useState<{file_token:string;name:string}[]>([]);
  const [finalToken,setFinalToken]=useState('');
  const [checkingFinal,setCheckingFinal]=useState(false);
  async function submit(event:FormEvent){
    event.preventDefault();setSaving(true);onError('');
    const review:MediaReview={expected_revision:item.revision,watched,context_checked:context,captions_checked:captions,crop_preset:crop,quality,reasons:reasons.split(',').map(value=>value.trim()).filter(Boolean)};
    try{await saveReview(item.clip_id,review);onStatus('Review saved. Organizer status and rights are unchanged.');onSaved();}
    catch(error){onError(error instanceof Error?error.message:'Review could not be saved. Reload and try again.');}
    finally{setSaving(false);}
  }
  async function loadFinalFiles(){setCheckingFinal(true);try{const result=await getFinalFiles(item.clip_id);setFinalFiles(result.items);setFinalToken(result.items[0]?.file_token??'');if(!result.items.length)onStatus('No validated _FINAL output is available in the configured editor folder.');}catch(problem){onError(problem instanceof Error?problem.message:'Final output files could not be checked.');}finally{setCheckingFinal(false);}}
  async function validateFinal(){if(!finalToken)return;setCheckingFinal(true);try{await validateFinalFile(item.clip_id,finalToken,item.revision);onStatus('Final output passed local media validation. Organizer status remains unknown.');onSaved();}catch(problem){onError(problem instanceof Error?problem.message:'Final output validation failed.');}finally{setCheckingFinal(false);}}
  return <article className="record media-record" data-clip-id={item.clip_id}>
    <div className="record-top"><div><h2>{item.relative_path?.split(/[\\/]/).at(-1)??`Clip ${item.clip_id.slice(0,8)}`}</h2><p className="metadata">{item.state} folder{item.discovered_at?` · ${new Date(item.discovered_at).toLocaleString('en-PH',{timeZone:'Asia/Manila'})} PHT`:''}</p></div><div className="actions"><span className="badge">{item.origin==='fixture'?'Fixture media':'Local media'}</span>{item.final_validation?.validated?<span className="badge enabled">Final output validated</span>:null}{item.relative_path?<button type="button" onClick={async()=>{try{await navigator.clipboard.writeText(item.relative_path!);onStatus('Relative library path copied.');}catch{onError('Clipboard access is unavailable. Select and copy the relative path manually.');}}}>Copy relative path</button>:null}</div></div>
    {item.relative_path?<p className="media-path"><code>{item.relative_path}</code></p>:null}
    {item.preview_asset_id?<video className="media-preview" controls preload="none" crossOrigin="use-credentials" src={`http://127.0.0.1:8765/api/v1/media/assets/${encodeURIComponent(item.preview_asset_id)}/preview`} aria-label="Local clip preview"/>:null}
    <form className="media-review" onSubmit={submit}>
      <h3>Human review</h3>
      <div className="review-checks"><label className="check"><input type="checkbox" checked={watched} onChange={event=>setWatched(event.target.checked)}/>Watched the clip</label><label className="check"><input type="checkbox" checked={context} onChange={event=>setContext(event.target.checked)}/>Checked surrounding context</label><label className="check"><input type="checkbox" checked={captions} onChange={event=>setCaptions(event.target.checked)}/>Checked captions</label></div>
      <div className="media-fields"><label>Crop<select value={crop} onChange={event=>setCrop(event.target.value as typeof crop)}><option value="preserve_source">Keep source framing</option><option value="center_9_16">Center crop, 9:16</option></select></label><label>Quality<select value={quality} onChange={event=>setQuality(event.target.value as typeof quality)}><option value="unknown">Not rated</option><option value="good">Good</option><option value="needs_work">Needs work</option><option value="unusable">Unusable</option></select></label><label>Review reasons<input value={reasons} onChange={event=>setReasons(event.target.value)} maxLength={500} placeholder="context_incomplete, captions_unclear"/><small>Separate reason codes with commas.</small></label></div>
      <div className="actions"><button className="primary" disabled={busy||saving}>{saving?'Saving review…':'Save review'}</button></div>
      <p className="hint">A review does not grant rights, change organizer status, approve promotion, publish or submit this clip.</p>
    </form>
    <div className="final-check"><h3>External editor output</h3><p className="hint">Validate a selected _FINAL.mp4 from the configured editor folder. This check does not move it into Approved.</p><div className="actions"><button type="button" disabled={checkingFinal||busy} onClick={()=>void loadFinalFiles()}>{checkingFinal?'Checking…':'Find final files'}</button>{finalFiles.length?<><label className="sr-only" htmlFor={`final-${item.clip_id}`}>Final output file</label><select id={`final-${item.clip_id}`} value={finalToken} onChange={event=>setFinalToken(event.target.value)}>{finalFiles.map(file=><option key={file.file_token} value={file.file_token}>{file.name}</option>)}</select><button type="button" disabled={checkingFinal||busy||!finalToken} onClick={()=>void validateFinal()}>{checkingFinal?'Validating…':'Validate final'}</button></>:null}</div></div>
  </article>;
}

export default function LibraryWorkspace(){
  const [auth,setAuth]=useState<'checking'|'locked'|'ready'>('checking');
  const [token,setToken]=useState('');
  const [busy,setBusy]=useState(false);
  const [loadedKey,setLoadedKey]=useState('');
  const [error,setError]=useState('');
  const [status,setStatus]=useState('');
  const [version,setVersion]=useState(0);
  const [folder,setFolder]=useState<'Verify'|'Approved'>('Verify');
  const [readiness,setReadiness]=useState<MediaReadiness|null>(null);
  const [profiles,setProfiles]=useState<{id:string;label:string;authorization:Record<string,unknown>|null;authorization_state:string}[]>([]);
  const [items,setItems]=useState<MediaItem[]>([]);
  const [total,setTotal]=useState(0);
  const loading=auth!=='ready'||loadedKey!==`${folder}:${version}`;
  const expired=useCallback(()=>{clearSession();setAuth('locked');},[]);
  const reload=useCallback(()=>{setVersion(value=>value+1);},[]);
  const handleError=useCallback((message:string)=>setError(message),[]);
  const handleStatus=useCallback((message:string)=>setStatus(message),[]);
  useEffect(()=>{let alive=true;session().then(()=>{if(alive)setAuth('ready');}).catch(problem=>{if(alive){setAuth('locked');if(!(problem instanceof ApiError)||problem.status!==401)setError(problem instanceof Error?problem.message:'Local service unavailable.');}});return()=>{alive=false;};},[]);
  useEffect(()=>{
    if(auth!=='ready')return;let alive=true;
    Promise.all([getMediaStatus(),getMedia(folder),getLocalProfiles()]).then(([nextStatus,page,profilePage])=>{if(!alive)return;setReadiness(nextStatus);setItems(page.items);setTotal(page.total);setProfiles(profilePage.items);setError('');setLoadedKey(`${folder}:${version}`);}).catch(problem=>{if(!alive)return;setItems([]);setTotal(0);setProfiles([]);setError(problem instanceof Error?problem.message:'Media could not be loaded.');setLoadedKey(`${folder}:${version}`);if(problem instanceof ApiError&&problem.status===401)expired();});
    return()=>{alive=false;};
  },[auth,folder,version,expired]);
  async function unlock(event:FormEvent){event.preventDefault();setBusy(true);setError('');try{await session(token);setToken('');setAuth('ready');}catch(problem){setError(problem instanceof Error?problem.message:'Unable to unlock.');}finally{setBusy(false);}}
  async function lock(){setBusy(true);try{await request('/session/logout','POST');clearSession();setAuth('locked');}catch(problem){setError(problem instanceof Error?problem.message:'Could not lock the workspace.');}finally{setBusy(false);}}
  return <div className="app-shell"><a className="skip" href="#library-workspace">Skip to library</a>
    <aside className="sidebar"><a className="brand" href="/creators"><span className="brand-mark" aria-hidden="true">C</span>ClipIntel</a><p className="eyebrow">LOCAL WORKSPACE</p><nav aria-label="Workspace"><a href="/creators">Creators &amp; sources</a><a href="/discover">Discover</a><a href="/library" aria-current="page">Library &amp; review</a></nav><div className="sidebar-foot"><span className="local-dot" aria-hidden="true"/>Local data<p>Asia/Manila · PHP 0 subscriptions</p></div></aside>
    <main id="library-workspace"><header className="topbar"><span>Library and human review</span>{auth==='ready'?<button type="button" disabled={busy} onClick={()=>void lock()}>Lock workspace</button>:<span className="badge">Private workspace</span>}</header>
      <div className="content">{auth==='checking'?<p role="status">Connecting to your local workspace…</p>:auth==='locked'?<section className="unlock panel"><h1>Unlock your workspace</h1><p>Use the one-time code in the protected file shown by your local launcher.</p><form onSubmit={unlock}><label>One-time code<input type="password" autoComplete="one-time-code" value={token} onChange={event=>setToken(event.target.value)} required/></label><button className="primary" disabled={busy}>{busy?'Unlocking…':'Unlock workspace'}</button></form>{error?<p role="alert" className="error-box">{error}</p>:null}</section>:<>
        <div className="page-heading"><div><h1>Library &amp; review</h1><p>Inspect local clips, preserve context and record a human review.</p></div><div className="actions"><button type="button" onClick={reload} disabled={busy}>Refresh</button></div></div>
        <p className="notice">Review records stay separate from acquisition rights and organizer decisions. Approved-folder promotion, publishing and campaign submission are not performed here.</p>
        {readiness?<p className="media-readiness" role="status"><strong>{readinessLabel(readiness)}</strong>{readiness.reason?` · ${readiness.reason.replaceAll('_',' ')}`:''}{readiness.fixture_mode?<span className="badge">Fixture runtime</span>:null}</p>:null}
        <p role="status" className="save-status">{status}</p>{error?<div role="alert" className="error-box">{error}<p>Previously loaded media may be stale.</p><button type="button" onClick={reload}>Retry</button></div>:null}
        <div className="media-tabs" aria-label="Media folder"><button type="button" aria-pressed={folder==='Verify'} onClick={()=>setFolder('Verify')}>Verify</button><button type="button" aria-pressed={folder==='Approved'} onClick={()=>setFolder('Approved')}>Approved</button><span>{total} clips</span></div>
        <ImportPanel profiles={profiles} onSaved={reload} onError={handleError} onStatus={handleStatus}/>
        {loading?<div className="media-skeleton" role="status" aria-label="Loading media"><span/><span/><span/></div>:items.length===0?<div className="empty"><h2>{folder==='Verify'?'No clips to review':'No clips in this folder'}</h2><p>{readiness?.state==='unknown'?'A registered media root and an authorized local import profile are needed before files appear here.':'The selected folder has no clips in the current view.'}</p><button type="button" onClick={reload}>Check again</button></div>:<section aria-label={`${folder} clips`} aria-busy={busy}>{items.map(item=><ClipReview key={item.clip_id} item={item} busy={busy} onSaved={reload} onError={handleError} onStatus={handleStatus}/>)}</section>}
        <footer>Local review does not establish usage permission, campaign eligibility or final human approval.</footer>
      </>}</div>
    </main>
  </div>;
}
