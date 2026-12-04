export type CandidateFilters={query:string;creator_id:string;group_id:string;source_id:string;platform_id:string;discovery_date:string;overnight:boolean;availability:string;min_duration:string;max_duration:string;min_score:string;sort:'newest'|'score'|'velocity'};
export const emptyFilters:CandidateFilters={query:'',creator_id:'',group_id:'',source_id:'',platform_id:'',discovery_date:'',overnight:false,availability:'',min_duration:'',max_duration:'',min_score:'',sort:'newest'};
export function buildCandidateQuery(filters:CandidateFilters,cursor?:string|null){
  const params=new URLSearchParams({limit:'50',sort:filters.sort});
  for(const key of ['query','creator_id','group_id','source_id','platform_id','availability'] as const){if(filters[key])params.set(key,filters[key]);}
  if(filters.discovery_date){
    if(!/^\d{4}-\d{2}-\d{2}$/.test(filters.discovery_date)||new Date(`${filters.discovery_date}T00:00:00Z`).toISOString().slice(0,10)!==filters.discovery_date)throw new Error('Choose a valid Asia/Manila discovery date.');
    params.set('discovery_date',filters.discovery_date);
  }
  for(const key of ['min_duration','max_duration','min_score'] as const){
    if(filters[key]==='')continue;
    const value=Number(filters[key]);
    if(!Number.isFinite(value)||value<0||(key==='min_score'&&value>100))throw new Error('Use nonnegative duration values and a score between 0 and 100.');
    params.set(key,String(value));
  }
  if(filters.min_duration!==''&&filters.max_duration!==''&&Number(filters.min_duration)>Number(filters.max_duration))throw new Error('Maximum duration must be at least the minimum duration.');
  if(filters.overnight)params.set('overnight','true');
  if(cursor)params.set('cursor',cursor);
  return params;
}
