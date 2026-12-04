'use client';
import {useEffect,useId,useRef,useState,type FormEvent} from 'react';
import {ZodError} from 'zod';
import {inputs,parseInput,type Kind,type Property} from './schemas';
import {ApiError,listing,request,type Entity,type Page} from './api';

export const singular:Record<Kind,string>={creators:'creator',groups:'group',platforms:'platform',sources:'source'};
const labels:Record<string,string>={display_name:'Name',label:'Source label',url:'Source URL',canonical_id:'Canonical ID (optional)',aliases:'Aliases',priority:'Priority',language:'Language',notes:'Notes',profile_label:'Profile label',editing_preset:'Editing preset preference',monitoring_interval:'Monitoring interval (seconds)',monitoring_schedule:'Schedule preference',adapter_key:'Adapter reference (optional)',content_type:'Content type',ownership:'Source ownership'};

export function RecordPicker({kind,label,value,onChange,multiple=true}:{kind:Kind;label:string;value:string[];onChange:(ids:string[])=>void;multiple?:boolean}){
  const [result,setResult]=useState<Page>({items:[],total:0,offset:0,limit:50});
  const [search,setSearch]=useState('');
  const [query,setQuery]=useState('');
  const [offset,setOffset]=useState(0);
  const [error,setError]=useState('');
  const [loading,setLoading]=useState(true);
  const id=useId();
  useEffect(()=>{
    let alive=true;
    listing(kind,query,offset).then(data=>{if(alive){setResult(data);setError('');setLoading(false);}}).catch(err=>{if(alive){setError(err.message);setLoading(false);}});
    return ()=>{alive=false;};
  },[kind,query,offset]);
  return <fieldset className="picker"><legend>{label}</legend>
    <div className="search-row"><label className="sr-only" htmlFor={id}>Search {label.toLowerCase()}</label><input id={id} value={search} onChange={e=>setSearch(e.target.value)} placeholder="Search records"/><button type="button" onClick={()=>{setLoading(true);setQuery(search);setOffset(0);}}>Search</button></div>
    {loading?<p>Loading choices…</p>:null}{error?<p role="alert">{error}</p>:null}
    <div className="choices">{result.items.filter(item=>!item.deactivated_at||value.includes(item.id)).map(item=><label className="check" key={item.id}><input type={multiple?'checkbox':'radio'} name={id} checked={value.includes(item.id)} onChange={()=>onChange(multiple?(value.includes(item.id)?value.filter(v=>v!==item.id):[...value,item.id]):[item.id])}/>{item.display_name??item.label}</label>)}</div>
    {!loading&&!result.items.length?<p className="muted">No matching {kind}. Add a record first.</p>:null}
    {value.filter(v=>!result.items.some(r=>r.id===v)).map(v=><p className="selected-id" key={v}>Selected: {v}<button type="button" onClick={()=>onChange(value.filter(id=>id!==v))}>Unlink</button></p>)}
    <div className="pager"><button type="button" disabled={!offset} onClick={()=>{setLoading(true);setOffset(Math.max(0,offset-50));}}>Previous choices</button><span>{value.length} selected</span><button type="button" disabled={offset+50>=result.total} onClick={()=>{setLoading(true);setOffset(offset+50);}}>Next choices</button></div>
  </fieldset>;
}

function defaults(kind:Kind,record?:Partial<Entity>){
  return Object.fromEntries(Object.entries(inputs[kind].properties).map(([key,property])=>[key,record?.[key]??property.default??(property.type==='array'?[]:property.anyOf?null:'')]));
}

function StorageGroup({ids,value,onChange}:{ids:string[];value:string;onChange:(value:string|null)=>void}){
  const [names,setNames]=useState<Record<string,string>>({});
  const [error,setError]=useState('');
  useEffect(()=>{
    let alive=true;
    Promise.all(ids.map(id=>request<Entity>(`/groups/${id}`))).then(rows=>{if(alive)setNames(Object.fromEntries(rows.map(row=>[row.id,row.display_name??'Unnamed group'])));}).catch(()=>{if(alive)setError('Group names could not be loaded. Refresh before selecting a destination.');});
    return()=>{alive=false;};
  },[ids]);
  return <div className="field"><label htmlFor="primary-storage-group">Primary storage group</label><select id="primary-storage-group" value={value} onChange={e=>onChange(e.target.value||null)}><option value="">{ids.length===1?'Use the selected group':'Choose a group'}</option>{ids.map(id=><option key={id} value={id}>{names[id]??'Loading group…'}</option>)}</select>{error?<p role="alert" className="error">{error}</p>:null}</div>;
}

export function EntityForm({kind,record,onSaved,onCancel}:{kind:Kind;record?:Partial<Entity>;onSaved:()=>void;onCancel:()=>void}){
  const [values,setValues]=useState<Record<string,unknown>>(()=>defaults(kind,record));
  const [aliases,setAliases]=useState(()=>Array.isArray(record?.aliases)?record.aliases.join('; '):'');
  const [error,setError]=useState('');
  const [fields,setFields]=useState<string[]>([]);
  const [busy,setBusy]=useState(false);
  const [duplicate,setDuplicate]=useState<Entity|null>(null);
  const heading=useRef<HTMLHeadingElement>(null);
  const summary=useRef<HTMLDivElement>(null);
  useEffect(()=>{heading.current?.focus();},[]);
  function change(key:string,value:unknown){setValues(old=>({...old,[key]:value}));setDuplicate(null);}
  async function save(e:FormEvent){
    e.preventDefault();setError('');setFields([]);setBusy(true);
    try{
      const payload=parseInput(kind,kind==='creators'?{...values,aliases:aliases.split(';').map(v=>v.trim()).filter(Boolean)}:values);
      if(record?.id) await request(`/${kind}/${record.id}`,'PATCH',{expected_revision:record.revision,patch:payload});
      else await request(`/${kind}`,'POST',payload);
      onSaved();
    }catch(err){
      if(err instanceof ZodError){setFields(err.issues.map(i=>String(i.path[0])));setError('Check the highlighted fields before saving.');}
      else if(err instanceof ApiError){
        setError(err.message);setFields(err.fields);
        if(kind==='sources'&&!record?.id&&err.status===409){
          // Offer explicit sharing only after finding the matching identity; never overwrite it silently.
          try{
            const candidates=await listing('sources',String(values.label));
            setDuplicate(candidates.items.find(item=>item.url===values.url&&item.platform_id===values.platform_id)??null);
          }catch{setError('The existing source could not be loaded. Refresh Sources and link it there.');}
        }
      }else setError('Unable to save. Check the fields and retry.');
      requestAnimationFrame(()=>summary.current?.focus());
    }finally{setBusy(false);}
  }
  function field(key:string,definition:Property){
    const config=definition.anyOf?.find(p=>p.type!=='null')??definition;
    const invalid=fields.includes(key);
    const common={id:'field-'+key,'aria-invalid':invalid,'aria-describedby':invalid?'error-'+key:undefined};
    const display=key==='aliases'?aliases:String(values[key]??'');
    return <div className="field" key={key}><label htmlFor={common.id}>{labels[key]??definition.title}</label>
      {config.enum?<select {...common} value={display} onChange={e=>change(key,e.target.value)}>{config.enum.map(v=><option key={v} value={v}>{v}</option>)}</select>:
      key==='notes'?<textarea {...common} rows={3} maxLength={config.maxLength} value={display} onChange={e=>change(key,e.target.value)}/>:
      <input {...common} value={display} type={config.type==='integer'?'number':'text'} min={config.minimum} max={config.maximum} maxLength={config.maxLength} onChange={e=>key==='aliases'?setAliases(e.target.value):change(key,config.type==='integer'?(e.target.value===''?null:Number(e.target.value)):definition.anyOf&&e.target.value===''?null:e.target.value)}/>}
      {key==='aliases'?<small>Separate alternative names with semicolons.</small>:null}
      {key==='monitoring_interval'?<small>Preference only. Monitoring adapters are not connected.</small>:null}
      {invalid?<small id={'error-'+key} className="error">Check this field.</small>:null}
    </div>;
  }
  return <section className="editor" aria-label={`${record?.id?'Edit':'Add'} ${singular[kind]}`}>
    <h2 tabIndex={-1} ref={heading}>{record?.id?'Edit':'Add'} {singular[kind]}</h2>
    {record?.storage_label?<p className="muted">Stable folder: <code>{record.storage_label}</code></p>:null}
    <form onSubmit={save}>
      {error?<div ref={summary} role="alert" tabIndex={-1} className="error-box">{error}{fields.map(key=><a key={key} href={'#field-'+key}>{labels[key]??key}</a>)}</div>:null}
      <fieldset disabled={busy} className="form-fields">
        {Object.entries(inputs[kind].properties).filter(([key])=>!['group_ids','creator_ids','platform_id','primary_storage_group_id'].includes(key)).map(([key,p])=>field(key,p))}
        {kind==='sources'?<RecordPicker kind="platforms" label="Platform" multiple={false} value={values.platform_id?[String(values.platform_id)]:[]} onChange={ids=>change('platform_id',ids[0]??'')}/>:null}
        {kind==='creators'||kind==='sources'?<RecordPicker kind="groups" label={kind==='creators'?'Group memberships':'Linked groups'} value={values.group_ids as string[]} onChange={ids=>{change('group_ids',ids);if(kind==='creators'&&!ids.includes(String(values.primary_storage_group_id)))change('primary_storage_group_id',null);}}/>:null}
        {kind==='creators'&&(values.group_ids as string[]).length>0?<StorageGroup ids={values.group_ids as string[]} value={String(values.primary_storage_group_id??'')} onChange={value=>change('primary_storage_group_id',value)}/>:null}
        {kind==='sources'?<RecordPicker kind="creators" label="Linked creators" value={values.creator_ids as string[]} onChange={ids=>change('creator_ids',ids)}/>:null}
        {kind==='sources'||kind==='platforms'?<p className="hint">Manual-only. Registering a source does not enable discovery or downloads. Acquisition and usage permissions start as unknown.</p>:null}
        <div className="actions"><button className="primary" type="submit">{busy?'Saving…':'Save '+singular[kind]}</button><button type="button" onClick={onCancel}>Cancel</button></div>
      </fieldset>
      {duplicate?<button type="button" onClick={async()=>{setBusy(true);try{await request('/sources','POST',{...parseInput(kind,values),expected_revision:duplicate.revision});onSaved();}catch(err){setError(err instanceof Error?err.message:'Unable to link.');}finally{setBusy(false);}}}>Link this existing source</button>:null}
    </form>
  </section>;
}

export function PermissionForm({source,onSaved}:{source:Entity;onSaved:()=>void}){
  const [error,setError]=useState('');
  const [busy,setBusy]=useState(false);
  async function submit(e:FormEvent<HTMLFormElement>){
    e.preventDefault();const form=new FormData(e.currentTarget);setBusy(true);setError('');
    try{
      const evidence={kind:form.get('kind'),status:form.get('status'),mechanism:form.get('mechanism'),scope:form.get('scope'),evidence_reference:form.get('reference'),checked_at:new Date(String(form.get('checked'))).toISOString(),expires_at:form.get('expiry')?new Date(String(form.get('expiry'))).toISOString():null,revoked_at:null};
      await request(`/sources/${source.id}/permissions`,'POST',{expected_revision:source.revision,evidence});onSaved();
    }catch(err){setError(err instanceof Error?err.message:'Check the evidence fields.');}finally{setBusy(false);}
  }
  return <details><summary>Permission evidence</summary><p className="muted">Record only evidence you have checked. Use document labels without private paths or credentials.</p><form onSubmit={submit} className="permission-form"><fieldset disabled={busy} className="form-fields">
    <label>Permission kind<select name="kind"><option value="acquisition">Acquisition</option><option value="usage">Usage</option></select></label>
    <label>Status<select name="status"><option>UNKNOWN</option><option>VERIFIED</option><option>DENIED</option></select></label>
    <label>Mechanism<input name="mechanism" maxLength={200}/></label><label>Authorized scope<textarea name="scope" maxLength={4000}/></label>
    <label>Evidence reference<input name="reference" maxLength={500}/></label><label>Checked at (local time)<input name="checked" type="datetime-local" required/></label>
    <label>Expires at (optional, local time)<input name="expiry" type="datetime-local"/></label>
    {error?<p role="alert" className="error">{error}</p>:null}<button type="submit">Save evidence</button></fieldset></form>
    <p>{(source.permission_evidence as unknown[]??[]).length} evidence entries retained.</p>
  </details>;
}
