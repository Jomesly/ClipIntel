'use client';
import {useEffect,useRef,useState} from 'react';
import {ApiError} from '../creators/api';
import {getSynchronizationStatus,refreshSynchronization,setSynchronizationPaused} from './api';
import {formatManila,type SynchronizationState} from './schemas';

const labels:Record<SynchronizationState['state'],string>={
  disabled:'Disabled',fixture:'Fixture synchronization','pending-config':'Configuration pending',syncing:'Synchronizing metadata',
  partial:'Partial coverage',stale:'Stale observations',paused:'Paused locally',quota:'Quota limited',
  conflict:'Synchronization conflict',blocked:'Blocked',offline:'Cloud offline',
};

type StatusProps={status:SynchronizationState|null;busy:boolean;loading?:boolean;error?:string;notice?:string;
  onReload:()=>void;onRefresh:()=>void;onPause:()=>void};

export function SynchronizationStatus({status,busy,loading=false,error='',notice='',onReload,onRefresh,onPause}:StatusProps){
  const canRefresh=Boolean(status?.fixture&&!['disabled','paused','blocked','syncing'].includes(status.state));
  return <section className="panel" aria-labelledby="synchronization-heading" aria-busy={busy||loading}>
    <div className="record-top"><div><h2 id="synchronization-heading">Cloud synchronization</h2>
      <p className="hint">Metadata and links only. Local files are processed on this PC.</p></div>
      {status?.fixture?<span className="badge">Fixture data</span>:null}</div>
    <p role="status">{loading?'Loading synchronization status…':status?labels[status.state]:'Sync status is unknown'}</p>
    <p className="notice">Live overnight monitoring has not been verified. Cloud deployment and remote credential storage remain disabled.</p>
    {error?<div className="error-box" role="alert">{error}<p>Sync status is unknown; previous observations may be stale. Manual links remain available.</p></div>:null}
    {status?<><dl className="discovery-facts">
      <div><dt>Last local sync · Asia/Manila</dt><dd>{formatManila(status.last_success)}</dd></div>
      <div><dt>Last observed cloud check · Asia/Manila</dt><dd>{formatManila(status.cloud_last_success)}</dd></div>
      <div><dt>Pending acknowledgements</dt><dd>{status.pending_ack}</dd></div>
      <div><dt>Pending configuration changes</dt><dd>{status.pending_config}</dd></div>
      <div><dt>Coverage</dt><dd>{status.coverage??'Unknown'}</dd></div>
    </dl>
      {status.last_error?<p className="error">Last synchronization error: {status.last_error.replaceAll('_',' ')}</p>:null}
      {status.state==='paused'?<p className="notice">Paused locally. Remote pause is pending until acknowledged; offline changes cannot instantly stop a remote worker.</p>:null}
      {status.gate_reasons.length?<details><summary>Synchronization requirements</summary><ul>{status.gate_reasons.map((reason,index)=><li key={index}>{reason.replaceAll('_',' ')}</li>)}</ul></details>:null}
    </>:null}
    <p className="save-status" role="status">{notice}</p>
    <div className="actions"><button disabled={busy||loading} onClick={onReload}>Reload sync status</button>
      <button disabled={busy||loading||!canRefresh} onClick={onRefresh}>Sync metadata now</button>
      {status&&status.state!=='disabled'?<button disabled={busy||loading} onClick={onPause}>{status.state==='paused'?'Resume synchronization':'Pause synchronization'}</button>:null}</div>
  </section>;
}

export function SynchronizationSection({version,onAuthExpired}:{version:number;onAuthExpired:()=>void}){
  const [status,setStatus]=useState<SynchronizationState|null>(null),[error,setError]=useState(''),[notice,setNotice]=useState('');
  const [loading,setLoading]=useState(true),[busy,setBusy]=useState(false);
  const requestVersion=useRef<symbol|null>(null),inFlight=useRef(false);
  function failed(err:unknown){
    setError(err instanceof ApiError?err.message:'Synchronization response is invalid. Reload sync status to retry.');
    if(err instanceof ApiError&&err.status===401)onAuthExpired();
  }
  useEffect(()=>{
    const sequence=Symbol();requestVersion.current=sequence;
    getSynchronizationStatus().then(next=>{if(sequence===requestVersion.current){setStatus(next);setError('');setLoading(false);}})
      .catch(err=>{if(sequence===requestVersion.current){setStatus(null);setError(err instanceof ApiError?err.message:'Synchronization response is invalid. Reload sync status to retry.');setLoading(false);if(err instanceof ApiError&&err.status===401)onAuthExpired();}});
    return()=>{requestVersion.current=null;};
  },[version,onAuthExpired]);
  async function act(action:()=>Promise<SynchronizationState>,message=''){
    if(inFlight.current)return;
    inFlight.current=true;const sequence=Symbol();requestVersion.current=sequence;setBusy(true);setError('');setNotice('');
    try{const next=await action();if(sequence===requestVersion.current){setStatus(next);setNotice(message);}}
    catch(err){if(sequence===requestVersion.current)failed(err);}
    finally{inFlight.current=false;setBusy(false);if(sequence===requestVersion.current)setLoading(false);}
  }
  return <SynchronizationStatus status={status} error={error} notice={notice} busy={busy} loading={loading}
    onReload={()=>{void act(getSynchronizationStatus);}}
    onRefresh={()=>{void act(refreshSynchronization,'Check the returned coverage and pending acknowledgements. A local check does not verify live overnight monitoring.');}}
    onPause={()=>{if(status){const paused=status.state!=='paused';void act(()=>setSynchronizationPaused(paused,status.revision),paused?'Local synchronization paused. Remote acknowledgement remains unverified.':'Local synchronization resumed; all live-access gates still apply.');}}}/>;
}
