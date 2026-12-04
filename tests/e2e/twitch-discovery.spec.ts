import {test,expect,type Page,type APIResponse} from '@playwright/test';
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import {spawn,type ChildProcess} from 'node:child_process';

const root=process.cwd();
const run=process.env.CLIPINTEL_TEST_ROOT!;
let data=path.join(run,'discovery-app-data');
const control=path.join(run,'discovery-control.json');
const webOrigin=process.env.CLIPINTEL_TEST_WEB_ORIGIN??'http://127.0.0.1:3107';
const apiOrigin=process.env.CLIPINTEL_TEST_API_ORIGIN??'http://127.0.0.1:8867';
const clientApi='http://127.0.0.1:8765';
const apiPort=Number(new URL(apiOrigin).port),webPort=Number(new URL(webOrigin).port);
const webBuild=JSON.parse(fs.readFileSync(path.join(root,'.local/web-build.json'),'utf8'));
let worker:ChildProcess|undefined,web:ChildProcess|undefined;
let csrf='';
let factoryMode:'fixture'|'unconfigured'|'secure'='fixture';
const environment={...process.env,CLIPINTEL_E2E_DATA_ROOT:data,CLIPINTEL_E2E_CONTROL:control,
  CLIPINTEL_E2E_CLOCK_EPOCH:String(Date.now()/1000),
  CLIPINTEL_E2E_WEB_ORIGIN:webOrigin,CLIPINTEL_E2E_API_ORIGIN:apiOrigin,CLIPINTEL_BUILD_DIR:webBuild.output,
  PYTHONPATH:[path.join(root,'apps/local-worker'),path.join(root,'tests/e2e')].join(path.delimiter),
  NEXT_TELEMETRY_DISABLED:'1'};

function mode(value:Record<string,unknown>){fs.writeFileSync(control,JSON.stringify({mode:'normal',...value}));}
function launch(executable:string,args:string[],name:string){
  const fd=fs.openSync(path.join(run,name+'.log'),'a');
  const child=spawn(executable,args,{cwd:root,env:environment,stdio:['ignore',fd,fd],windowsHide:true});
  fs.closeSync(fd);return child;
}
async function freePort(port:number){
  if([3000,8765].includes(port)||port<1024||port>65535)throw new Error('Discovery tests require dedicated non-production loopback ports.');
  await new Promise<void>((resolve,reject)=>{
    const probe=net.createServer();probe.once('error',()=>reject(new Error(`Test port ${port} is occupied; no process was stopped.`)));
    probe.listen(port,'127.0.0.1',()=>probe.close(error=>error?reject(error):resolve()));
  });
}
async function ready(origin:string,child:ChildProcess){
  for(let i=0;i<120;i++){
    if(child.exitCode!==null)throw new Error('Isolated process exited; inspect the generated test logs.');
    try{if((await fetch(origin,{signal:AbortSignal.timeout(1000)})).ok)return;}catch{}
    await new Promise(resolve=>setTimeout(resolve,250));
  }
  throw new Error('Isolated process did not become ready.');
}
async function stop(child:ChildProcess|undefined){
  if(!child||child.exitCode!==null)return;
  await new Promise<void>((resolve,reject)=>{
    const timeout=setTimeout(()=>reject(new Error('Isolated process did not stop; no unrelated process was terminated.')),15000);
    child.once('exit',()=>{clearTimeout(timeout);resolve();});child.kill();
  });
}
async function startWorker(){
  const factory=factoryMode==='fixture'?'fixture_worker:create_fixture_app':factoryMode==='secure'?'fixture_worker:create_secure_fixture_app':'fixture_worker:create_unconfigured_app';
  worker=launch(path.join(root,'.venv/Scripts/python.exe'),['-B','-m','uvicorn',factory,'--factory','--host','127.0.0.1','--port',String(apiPort),'--no-access-log'],'discovery-worker');
  await ready(apiOrigin+'/api/v1/health',worker);
}
async function reroute(page:Page){
  // Redirect only this isolated browser's client API calls. The user's service is never touched.
  await page.route(clientApi+'/api/v1/**',async route=>{
    if(!await page.evaluate(()=>navigator.onLine)){await route.abort('internetdisconnected');return;}
    const target=apiOrigin+new URL(route.request().url()).pathname+new URL(route.request().url()).search;
    try{
      const response=await route.fetch({url:target,maxRedirects:0,headers:{...route.request().headers(),host:new URL(apiOrigin).host}});
      await route.fulfill({response});
    }catch{await route.abort('connectionfailed').catch(()=>{});}
  });
}
async function unlock(page:Page,heading='Discover'){
  await expect(page.getByRole('heading',{name:'Unlock your workspace',exact:true})).toBeVisible();
  const token=JSON.parse(fs.readFileSync(path.join(data,'bootstrap.json'),'utf8')).token;
  await page.getByLabel('One-time code',{exact:true}).fill(token);
  await page.getByRole('button',{name:'Unlock workspace',exact:true}).click();
  await expect(page.getByRole('heading',{name:heading,exact:true})).toBeVisible();
  const response=await page.request.get(apiOrigin+'/api/v1/session');
  expect(response.ok()).toBe(true);csrf=(await response.json()).csrf_token;
}
async function mutate(page:Page,resource:string,body:unknown,method='POST'):Promise<APIResponse>{
  return page.request.fetch(apiOrigin+'/api/v1'+resource,{method,data:body,headers:{Origin:webOrigin,'X-CSRF-Token':csrf}});
}
async function configure(page:Page,kind:string,body:unknown){
  const response=await mutate(page,'/'+kind,body);expect(response.ok()).toBe(true);return response.json();
}
async function confirmSource(page:Page,label:string){
  const controls=page.getByRole('region',{name:/Fixture monitoring|Monitoring paused/});
  const selector=controls.getByRole('combobox',{name:'Source account',exact:true});
  if(!await selector.isVisible())await controls.getByText('Connect a configured source account',{exact:true}).click();
  await selector.selectOption({label});
  await controls.getByRole('button',{name:'Preview account identity',exact:true}).click();
  await expect(controls.getByRole('heading',{name:'Confirm source identity',exact:true})).toBeVisible();
  await controls.getByRole('checkbox',{name:'I confirm this is the intended source account and authorize metadata monitoring.',exact:true}).check();
  await controls.getByRole('button',{name:'Confirm account',exact:true}).click();
  await expect(page.getByRole('status').filter({hasText:'Source identity confirmed'})).toBeVisible();
}
async function freshWorker(name:string,selected:'fixture'|'unconfigured'|'secure'='fixture'){
  await stop(worker);data=path.join(run,name);environment.CLIPINTEL_E2E_DATA_ROOT=data;factoryMode=selected;await startWorker();
}

test.beforeAll(async()=>{
  if(!process.env.CLIPINTEL_E2E_DISCOVERY)throw new Error('Use npm run test:e2e -- --discovery --project=chromium.');
  await freePort(webPort);await freePort(apiPort);mode({});await startWorker();
  web=launch(process.execPath,[path.join(root,'node_modules/next/dist/bin/next'),'start',path.join(root,'apps/web'),'--hostname','127.0.0.1','--port',String(webPort)],'discovery-web');
  await ready(webOrigin,web);
});
test.afterAll(async()=>{await stop(web);await stop(worker);});

test('fixture discovery, dynamic source confirmation and real restart persistence',async({page,browserName})=>{
  await reroute(page);await page.goto('/discover');await unlock(page);
  await expect(page.getByText('Fixture mode · synthetic API responses for testing. No live integration is verified.')).toBeVisible();
  const platform=await configure(page,'platforms',{display_name:'Fixture stream network',adapter_key:'twitch'});
  const secondPlatform=await configure(page,'platforms',{display_name:'Fixture alternate platform label',adapter_key:'twitch'});
  const group=await configure(page,'groups',{display_name:'Fixture discovery collective'});
  const creator=await configure(page,'creators',{display_name:'Fixture source owner',group_ids:[group.id]});
  const secondCreator=await configure(page,'creators',{display_name:'Fixture independent owner'});
  const source=await configure(page,'sources',{platform_id:platform.id,label:'Fixture shared main',url:'https://www.twitch.tv/fixture_alex',creator_ids:[creator.id,secondCreator.id],group_ids:[group.id]});
  await configure(page,'sources',{platform_id:platform.id,label:'Fixture second account',url:'https://www.twitch.tv/fixture_bea',creator_ids:[creator.id]});
  await configure(page,'sources',{platform_id:platform.id,label:'Fixture third account',url:'https://www.twitch.tv/fixture_cai',creator_ids:[creator.id]});
  const duplicateSource=await configure(page,'sources',{platform_id:secondPlatform.id,label:'Fixture same provider identity',url:'https://www.twitch.tv/fixture_alex',creator_ids:[secondCreator.id]});
  await page.getByRole('button',{name:'Reload local queue',exact:true}).click();
  await confirmSource(page,'Fixture shared main');
  await confirmSource(page,'Fixture same provider identity');
  await expect(page.getByRole('heading',{name:'Monitoring paused',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'Resume monitoring',exact:true}).click();
  await page.getByRole('button',{name:'Check sources',exact:true}).click();
  await expect.poll(async()=>{
    const response=await page.request.get(apiOrigin+'/api/v1/discovery/candidates');
    return (await response.json()).total;
  }).toBe(2);
  await page.getByRole('button',{name:'Reload local queue',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Fixture shared conversation',exact:true})).toBeVisible();
  await expect(page.getByText('Fixture data',{exact:true}).first()).toBeVisible();
  const card=page.getByRole('article').filter({has:page.getByRole('heading',{name:'Fixture shared conversation',exact:true})});
  await expect(card).toContainText('Fixture shared main');
  await expect(card).toContainText('Fixture same provider identity');
  await expect(card.getByRole('link',{name:'Original source'})).toHaveAttribute('href','https://clips.twitch.tv/FixtureConversation');
  await expect(card.getByText('0 s',{exact:true})).toBeVisible();
  await expect(card.getByText('Unknown',{exact:true}).first()).toBeVisible();
  await page.getByText('Filter candidates',{exact:true}).click();
  await page.getByRole('combobox',{name:'Sources',exact:true}).selectOption(source.id);
  await page.getByLabel('Discovery date',{exact:true}).fill('2026-11-30');
  await page.getByRole('button',{name:'Apply filters',exact:true}).click();
  await expect(page.getByText('2 matching candidates',{exact:false})).toBeVisible();
  const before=(await (await page.request.get(apiOrigin+'/api/v1/discovery/candidates')).json()).items;
  expect(before[0].source_ids).toEqual(expect.arrayContaining([source.id,duplicateSource.id]));
  const cookies=await page.context().cookies(apiOrigin+'/api/v1/session');
  expect(cookies.find(cookie=>cookie.name==='clipintel_session')?.httpOnly).toBe(true);
  expect(cookies.find(cookie=>cookie.name==='clipintel_session')?.sameSite).toBe('Strict');
  await page.screenshot({path:path.join(run,'discovery-desktop.png'),fullPage:true});
  await page.getByRole('button',{name:'Pause monitoring',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Monitoring paused',exact:true})).toBeVisible();
  await stop(worker);await startWorker();await page.reload();await unlock(page);
  await expect(page.getByRole('heading',{name:'Monitoring paused',exact:true})).toBeVisible();
  await expect(page.getByRole('heading',{name:'Fixture shared conversation',exact:true})).toBeVisible();
  const after=(await (await page.request.get(apiOrigin+'/api/v1/discovery/candidates')).json()).items;
  expect(after.map((item:{id:string})=>item.id).sort()).toEqual(before.map((item:{id:string})=>item.id).sort());
  expect(after[0].discovered_at).toBe(before[0].discovered_at);
  await page.setViewportSize({width:390,height:844});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBe(true);
  await page.keyboard.press('Tab');expect(await page.evaluate(()=>document.activeElement?.tagName)).not.toBe('BODY');
  await page.screenshot({path:path.join(run,'discovery-mobile.png'),fullPage:true});
  await page.context().setOffline(true);
  await page.getByRole('button',{name:'Reload local queue',exact:true}).click();
  await expect(page.getByRole('alert').filter({hasText:'Previously loaded information may be stale.'})).toContainText('Local service unavailable');
  await page.context().setOffline(false);
  await stop(worker);factoryMode='unconfigured';await startWorker();await page.reload();await unlock(page);
  await expect(page.getByRole('heading',{name:'Fixture shared conversation',exact:true})).toBeVisible();
  await expect(page.getByText('Fixture data',{exact:true}).first()).toBeVisible();
  await expect(page.getByRole('button',{name:'Check sources',exact:true})).toBeDisabled();
  const persisted=(await (await page.request.get(apiOrigin+'/api/v1/discovery/candidates')).json()).items;
  expect(persisted.every((item:{provenance:string;fixture:boolean})=>item.provenance==='fixture'&&item.fixture)).toBe(true);
  fs.writeFileSync(path.join(run,'discovery-evidence.json'),JSON.stringify({browser:browserName,version:page.context().browser()?.version(),fixture_only:true,worker_restarted:true,fixture_provenance_survived_unconfigured_restart:true,candidates:after.length,source_accounts:4,provider_accounts:1,source_ids:[source.id,duplicateSource.id],candidate_ids:after.map((item:{id:string})=>item.id),live_verified:false},null,2));
});

test('missing credentials remain blocked after switching to the real unconfigured runtime',async({page})=>{
  await freshWorker('unconfigured-app-data','unconfigured');await reroute(page);await page.goto('/discover');await unlock(page);
  await expect(page.getByRole('heading',{name:'Monitoring paused',exact:true})).toBeVisible();
  const monitoring=page.getByRole('region',{name:'Monitoring paused',exact:true});
  await expect(monitoring.locator('.discovery-integration').filter({has:page.getByRole('heading',{name:'twitch',exact:true})}).getByText('Credentials missing',{exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'Check sources',exact:true})).toBeDisabled();
  await expect(page.getByText('Fixture mode · synthetic API responses for testing. No live integration is verified.')).toHaveCount(0);
  const settings=await (await page.request.get(apiOrigin+'/api/v1/discovery/settings')).json();
  expect(settings.live_enabled).toBe(false);expect(settings.fixture_mode).toBe(false);
});

test('empty, partial, provider error and rate-limited fixture checks remain distinct',async({page})=>{
  await reroute(page);
  const outcomes=[
    {mode:'empty',outcome:'empty',code:null},
    {mode:'partial',outcome:'partial',code:null},
    {mode:'failure',outcome:'partial',code:'provider_unavailable'},
    {mode:'rate_limited',outcome:'partial',code:'rate_limited'},
  ];
  for(const expected of outcomes){
    mode({mode:expected.mode});await freshWorker(expected.mode+'-app-data');await page.goto('/discover');await unlock(page);
    const platform=await configure(page,'platforms',{display_name:'Fixture outcome network',adapter_key:'twitch'});
    const creator=await configure(page,'creators',{display_name:'Fixture outcome creator'});
    await configure(page,'sources',{platform_id:platform.id,label:'Fixture outcome source',url:'https://www.twitch.tv/fixture_alex',creator_ids:[creator.id]});
    await page.getByRole('button',{name:'Reload local queue',exact:true}).click();await confirmSource(page,'Fixture outcome source');
    await page.getByRole('button',{name:'Resume monitoring',exact:true}).click();
    await expect(page.getByRole('heading',{name:'Fixture monitoring',exact:true})).toBeVisible();
    await page.getByRole('button',{name:'Check sources',exact:true}).click();
    await expect.poll(async()=>{
      const result=await (await page.request.get(apiOrigin+'/api/v1/discovery/runs')).json();
      return result.items.find((item:{outcome:string;error_code:string|null})=>item.outcome===expected.outcome&&item.error_code===expected.code)?.outcome;
    },{timeout:25000}).toBe(expected.outcome);
    await page.getByRole('button',{name:'Reload local queue',exact:true}).click();
    const runRegion=page.getByRole('region',{name:'Recent monitoring runs',exact:true});
    await expect(runRegion.getByText(expected.outcome,{exact:true}).first()).toBeVisible();
    await expect(runRegion.getByText('Fixture data',{exact:true}).first()).toBeVisible();
    if(expected.code)await expect(runRegion.getByText(expected.code.replaceAll('_',' '),{exact:true}).first()).toBeVisible();
    if(expected.mode==='empty')await expect(page.getByText('0 matching candidates',{exact:false})).toBeVisible();
    await page.getByRole('button',{name:'Pause monitoring',exact:true}).click();
    await expect(page.getByRole('heading',{name:'Monitoring paused',exact:true})).toBeVisible();
  }
  mode({});
});

test('stale source confirmation is rejected and secure cookies work on the isolated loopback host',async({page})=>{
  mode({});await freshWorker('secure-cookie-app-data','secure');await reroute(page);await page.goto('/discover');await unlock(page);
  const cookies=await page.context().cookies(apiOrigin+'/api/v1/session');
  const cookie=cookies.find(item=>item.name==='clipintel_session');
  expect(cookie?.secure).toBe(true);expect(cookie?.httpOnly).toBe(true);expect(cookie?.sameSite).toBe('Strict');
  await page.reload();await expect(page.getByRole('heading',{name:'Discover',exact:true})).toBeVisible();
  const platform=await configure(page,'platforms',{display_name:'Fixture revision network',adapter_key:'twitch'});
  const creator=await configure(page,'creators',{display_name:'Fixture revision creator'});
  const source=await configure(page,'sources',{platform_id:platform.id,label:'Fixture revision source',url:'https://www.twitch.tv/fixture_alex',creator_ids:[creator.id]});
  await page.getByRole('button',{name:'Reload local queue',exact:true}).click();
  const controls=page.getByRole('region',{name:'Monitoring paused',exact:true});
  await controls.getByText('Connect a configured source account',{exact:true}).click();
  await controls.getByRole('combobox',{name:'Source account',exact:true}).selectOption({label:'Fixture revision source'});
  await controls.getByRole('button',{name:'Preview account identity',exact:true}).click();
  await expect(controls.getByRole('heading',{name:'Confirm source identity',exact:true})).toBeVisible();
  const changed=await mutate(page,'/sources/'+source.id,{expected_revision:source.revision,patch:{label:'Fixture revision source edited'}},'PATCH');
  expect(changed.ok()).toBe(true);
  await controls.getByRole('checkbox',{name:'I confirm this is the intended source account and authorize metadata monitoring.',exact:true}).check();
  await controls.getByRole('button',{name:'Confirm account',exact:true}).click();
  await expect(page.getByRole('alert').filter({hasText:'This record changed'})).toBeVisible();
  const integrations=await (await page.request.get(apiOrigin+'/api/v1/integrations')).json();
  expect(integrations.items.flatMap((item:{source_bindings:unknown[]})=>item.source_bindings)).toHaveLength(0);
  fs.writeFileSync(path.join(run,'secure-cookie-evidence.json'),JSON.stringify({browser:page.context().browser()?.version(),loopback_host:'127.0.0.1',secure:true,http_only:true,same_site:'Strict',reload_authenticated:true,stale_confirmation_rejected:true,fixture_only:true,live_verified:false},null,2));
});
