'use client';
import {useState} from 'react';
import {request} from './api';
type Preview={id:string;digest:string;can_apply:boolean;count:number;errors:{collection:string;row:number;message:string;fields:string[]}[];duplicates:{collection:string;row:number;existing_id:string;action:string}[]};
export function Transfer({onStatus}:{onStatus:(status:string)=>void}){
  const [text,setText]=useState('');
  const [format,setFormat]=useState('json');
  const [merge,setMerge]=useState(false);
  const [preview,setPreview]=useState<Preview|null>(null);
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  async function inspect(){
    setBusy(true);setError('');setPreview(null);
    try{setPreview(await request(`/imports/preview?format=${format}&duplicate_policy=${merge?'merge':'reject'}`,'POST',text,true));}
    catch(err){setError(err instanceof Error?err.message:'Import preview failed.');}finally{setBusy(false);}
  }
  async function confirm(){
    if(!preview)return;setBusy(true);setError('');
    try{const result=await request<{applied:number}>(`/imports/${preview.id}/confirm`,'POST',{digest:preview.digest});onStatus(`Imported ${result.applied} records. Configuration is saved locally.`);setPreview(null);}
    catch(err){setError(err instanceof Error?err.message:'Confirmation failed. Preview again.');}finally{setBusy(false);}
  }
  async function download(format:string){
    setBusy(true);setError('');
    try{
      const data=await request<unknown>(`/exports/configuration?format=${format}`);
      const blob=new Blob([format==='json'?JSON.stringify(data,null,2):String(data)],{type:format==='json'?'application/json':'text/csv'});
      const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=`clipintel-configuration.${format}`;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
    }catch(err){setError(err instanceof Error?err.message:'Export failed.');}finally{setBusy(false);}
  }
  return <div className="transfer"><section className="panel"><h2>Back up your configuration</h2><p>Export groups, creators, platforms, source links and permission evidence. Media and credentials are excluded.</p><div className="actions"><button disabled={busy} onClick={()=>download('json')}>Export JSON</button><button disabled={busy} onClick={()=>download('csv')}>Export CSV</button></div></section>
    <section className="panel"><h2>Preview an import</h2><p>Nothing is saved until you confirm. Previews expire after 15 minutes; configuration changes require a new preview.</p>
      <fieldset disabled={busy} className="form-fields"><label>Format<select value={format} onChange={e=>{setFormat(e.target.value);setPreview(null);}}><option value="json">JSON</option><option value="csv">CSV</option></select></label>
      <label>Import file<input type="file" accept=".json,.csv" onChange={async e=>{setPreview(null);const file=e.target.files?.[0];if(file){if(file.size>5_000_000){setError('Import limit is 5 MB.');setText('');return;}setText(await file.text());setFormat(file.name.toLowerCase().endsWith('.csv')?'csv':'json');}}}/></label>
      <label>Or paste configuration<textarea rows={6} value={text} onChange={e=>{setText(e.target.value);setPreview(null);}} spellCheck={false}/></label>
      <label className="check"><input type="checkbox" checked={merge} onChange={e=>{setMerge(e.target.checked);setPreview(null);}}/>Allow merging existing identities</label>
      <p className="hint">Merge updates matching records and adds shared-source links. Review the duplicate list before confirming. Limit: 5 MB or 10,000 rows per import.</p>
      <button className="primary" disabled={!text} onClick={inspect}>Preview import</button></fieldset>
      {error?<p role="alert" className="error-box">{error}</p>:null}
      {preview?<div className="preview"><h3>Import preview</h3><p>{preview.count} records · {preview.errors.length} errors · {preview.duplicates.length} existing identities</p>
        {preview.duplicates.length&&!merge?<p>Existing identities need merge approval.</p>:null}
        {preview.errors.length?<ul>{preview.errors.map((row,i)=><li key={i}>{row.collection}, row {row.row}: {row.message} {row.fields?.join(', ')}</li>)}</ul>:null}
        {preview.duplicates.length?<details><summary>Review matching identities</summary><ul>{preview.duplicates.map((row,i)=><li key={i}>{row.collection} row {row.row}: merge into {row.existing_id}</li>)}</ul></details>:null}
        <button className="primary" disabled={!preview.can_apply||busy} onClick={confirm}>Confirm import</button></div>:null}
    </section></div>;
}
