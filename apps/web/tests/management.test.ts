import { describe,it,expect } from 'vitest';
import { parseInput } from '../features/creators/schemas';
describe('shared management contract',()=>{
  it('accepts arbitrary platforms and supplies safe creator defaults',()=>{
    expect(parseInput('platforms',{display_name:'Fixture network'}).display_name).toBe('Fixture network');
    const creator=parseInput('creators',{display_name:'Independent fixture'});
    expect(creator.priority).toBe('normal');
    expect(creator.group_ids).toEqual([]);
  });
  it('preserves distinct same-platform links and rejects invalid references',()=>{
    const platform_id='64a211d7-d9f3-4a47-8f5a-110707cd1ac7';
    const creator_ids=['88a269b6-454c-4aac-9d7f-1d0e160b36ef'];
    const first=parseInput('sources',{platform_id,creator_ids,label:'First',url:'https://example.com/Case'});
    const second=parseInput('sources',{platform_id,creator_ids,label:'Second',url:'https://example.com/case'});
    expect(first.url).not.toBe(second.url);
    expect(()=>parseInput('sources',{platform_id:'wrong',label:'No',url:'https://example.com'})).toThrow();
  });
  it('rejects missing names, invalid intervals and mass assignment',()=>{
    expect(()=>parseInput('creators',{display_name:''})).toThrow();
    expect(()=>parseInput('creators',{display_name:'Fixture',monitoring_interval:0})).toThrow();
    expect(()=>parseInput('creators',{display_name:'Fixture',storage_label:'Unsafe'})).toThrow();
  });
});
