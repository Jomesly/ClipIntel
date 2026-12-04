import {useState} from 'react';
import type {Entity} from '../creators/api';
import {discoveryStatus,formatManila,type BindingPreview,type Integration,type MonitoringSettings} from '../discover/schemas';

type Props={settings:MonitoringSettings;integrations:Integration[];sources:Entity[];platforms?:Entity[];busy:boolean;preview:BindingPreview|null;onPause:()=>void;onPreview:(source:Entity)=>void;onConfirm:(preview:BindingPreview)=>void;onDismiss:()=>void};

function ConfirmAccount({preview,busy,onConfirm,onDismiss}:{preview:BindingPreview;busy:boolean;onConfirm:Props['onConfirm'];onDismiss:()=>void}){
  const [confirmed,setConfirmed]=useState(false);
  return <section className="preview" aria-label="Confirm discovered source identity"><h3>Confirm source identity</h3>
    <p><strong>{preview.account.display_name}</strong> · {preview.account.login}</p><p className="hint">Provider account ID: <code>{preview.account.provider_account_id}</code></p>
    <p className="hint">Preview expires {formatManila(preview.expires_at)} · Asia/Manila.</p>
    {preview.conflict?<p className="error-box">{preview.conflict}</p>:null}
    {preview.warnings.length?<ul>{preview.warnings.map((warning,index)=><li key={index}>{warning}</li>)}</ul>:null}
    <label className="check"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)} disabled={busy||Boolean(preview.conflict)}/>I confirm this is the intended source account and authorize metadata monitoring.</label>
    <p className="hint">This confirms identity only. Acquisition and content reuse permissions remain separate.</p>
    <div className="actions"><button className="primary" disabled={!confirmed||busy||Boolean(preview.conflict)} onClick={()=>onConfirm(preview)}>Confirm account</button><button disabled={busy} onClick={onDismiss}>Cancel identity preview</button></div>
  </section>;
}

export function IntegrationControls({settings,integrations,sources,platforms=[],busy,preview,onPause,onPreview,onConfirm,onDismiss}:Props){
  const [sourceId,setSourceId]=useState('');
  const source=sources.find(item=>item.id===sourceId);
  const namespace=platforms.find(item=>item.id===source?.platform_id)?.adapter_key;
  const integration=integrations.find(item=>item.namespace===namespace);
  const permitted=integration?integration.status==='ready'||integration.status==='fixture-ready':!platforms.length&&(settings.live_enabled||settings.fixture_mode);
  return <section className="panel" aria-labelledby="monitoring-heading"><div className="record-top"><div><p className="eyebrow">LOCAL MONITORING</p><h2 id="monitoring-heading">{discoveryStatus(settings)}</h2></div><button disabled={busy} onClick={onPause}>{settings.paused?'Resume monitoring':'Pause monitoring'}</button></div>
    <p className="hint">Local checks run while this PC and the worker are running. Overnight cloud monitoring is not connected.</p>
    {settings.fixture_mode?<p className="notice">Fixture mode · synthetic API responses for testing. No live integration is verified.</p>:null}
    {settings.gate_reasons.length?<ul className="discovery-gates">{settings.gate_reasons.map((reason,index)=><li key={index}>{reason}</li>)}</ul>:null}
    {integrations.map(integration=><div key={integration.namespace} className="discovery-integration"><h3>{integration.display_name??integration.namespace}</h3><p className="hint">{integration.capability.replaceAll('-',' ')} · {integration.status.replaceAll('_',' ')}</p><p>{integration.credentials_present?'Credentials present for this session':'Credentials missing'}</p>
      {!integration.credentials_present?<p className="hint">Configure provider credentials with ClipIntel’s private local setup. Never paste a secret into this page or chat.</p>:null}
      {integration.gate_reasons.length?<ul className="discovery-gates">{integration.gate_reasons.map(reason=><li key={reason}>{reason}</li>)}</ul>:null}
      {integration.source_bindings.length?<ul className="history">{integration.source_bindings.map((binding,index)=><li key={`${binding.source_id}-${index}`}>{binding.source_label??sources.find(item=>item.id===binding.source_id)?.label??'Configured source'} · {binding.enabled?'Monitoring enabled':'Monitoring disabled'}{binding.provider_account_id?` · account ${binding.provider_account_id}`:''}</li>)}</ul>:<p className="muted">No confirmed source bindings.</p>}
    </div>)}
    <details><summary>Connect a configured source account</summary>
      {sources.length?<><label>Source account<select value={sourceId} onChange={e=>{setSourceId(e.target.value);onDismiss();}} disabled={busy}><option value="">Choose a source</option>{sources.map(item=><option key={item.id} value={item.id}>{item.label??item.display_name??item.id}</option>)}</select></label><p className="hint">Resolve the configured source through the provider, then confirm the returned identity. Shared source accounts are monitored once.</p><button disabled={!source||busy||!permitted} onClick={()=>{if(source)onPreview(source);}}>Preview account identity</button>{!permitted?<p className="hint">Resolve the live-readiness blockers above before provider lookup.</p>:null}</>:<p className="muted">No source accounts configured. Add them in <a href="/creators">Creators and sources</a>.</p>}
      {preview?<ConfirmAccount key={preview.preview_id} preview={preview} busy={busy} onConfirm={onConfirm} onDismiss={onDismiss}/>:null}
    </details>
  </section>;
}
