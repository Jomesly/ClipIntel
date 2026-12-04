import type {Kind} from './schemas';
export type Entity={id:string;revision:number;active:boolean;deactivated_at:string|null;display_name?:string;label?:string;storage_label?:string;capability?:string;url?:string;group_ids?:string[];creator_ids?:string[];platform_id?:string;permissions?:Record<string,string>;effective_enabled?:boolean;memberships?:{id:string;group_id:string;active:boolean}[];associations?:{id:string;kind:string;target_id:string;active:boolean}[];[key:string]:unknown};
export type Page={items:Entity[];total:number;limit:number;offset:number};
export class ApiError extends Error {
  constructor(message:string,public status=0,public fields:string[]=[]){super(message);}
}
const base='http://127.0.0.1:8765/api/v1';
let csrf='';
export function clearSession(){csrf='';}
export async function request<T>(path:string,method='GET',data?:unknown,raw=false,extraHeaders?:Record<string,string>):Promise<T>{
  let response:Response;
  try {
    response=await fetch(base+path,{method,credentials:'include',cache:'no-store',headers:{...extraHeaders,...(method!=='GET'?{'X-CSRF-Token':csrf}:{}),...(data!==undefined?{'Content-Type':raw?'text/plain':'application/json'}:{})},body:data===undefined?undefined:raw?data as string:JSON.stringify(data),signal:AbortSignal.timeout(15000)});
  }catch{throw new ApiError('Local service unavailable. Check that ClipIntel is running, then retry.');}
  if(!response.ok){
    const result=await response.json().catch(()=>({}));
    throw new ApiError(result.error?.message??'Request failed. Retry after checking the local service.',response.status,result.error?.fields??[]);
  }
  if(path.startsWith('/exports/')&&path.includes('format=csv'))return await response.text() as T;
  return await response.json() as T;
}
export async function session(token?:string){
  const value=await request<{csrf_token:string}>(token?'/session/bootstrap':'/session',token?'POST':'GET',token?{token}:undefined);
  csrf=value.csrf_token;
}
export function listing(kind:Kind,query='',offset=0,filter=''){
  return request<Page>(`/${kind}?limit=50&offset=${offset}&query=${encodeURIComponent(query)}${filter}`);
}
