/** Live construction stays closed until separately approved deployment acceptance. */
export default {
  async scheduled(_event:ClipIntelScheduledEvent,_environment:unknown,_context?:ClipIntelExecutionContext){
    return {status:'disabled' as const,reason:'live_cloud_activation_not_approved'};
  },
  async fetch(_request:Request,_environment:unknown){return new Response('Not found',{status:404,headers:{'Cache-Control':'no-store'}});}
};
