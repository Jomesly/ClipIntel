import {describe,expect,it} from 'vitest';
import {mediaItemSchema,mediaPageSchema,mediaReadinessSchema} from '../features/library/schemas';

describe('local library contract',()=>{
  it('keeps readiness and organizer state distinct',()=>{
    const readiness=mediaReadinessSchema.parse({state:'reentry_required',reason:'permission_expired'});
    expect(readiness.state).toBe('reentry_required');
    const clip=mediaItemSchema.parse({clip_id:'clip-fixture',revision:2,state:'Verify',origin:'fixture',organizer_status:'unknown'});
    expect(clip.state).toBe('Verify');
    expect(clip.organizer_status).toBe('unknown');
  });

  it('accepts paged Verify and Approved results and rejects unsafe arbitrary states',()=>{
    const page=mediaPageSchema.parse({items:[],total:0,limit:50,offset:0,readiness:'unknown'});
    expect(page.total).toBe(0);
    expect(mediaItemSchema.parse({clip_id:'clip-fixture',revision:1,state:'Verify',review:null,final_validation:null}).review).toBeNull();
    expect(()=>mediaItemSchema.parse({clip_id:'x',revision:1,state:'Published'})).toThrow();
  });
});
