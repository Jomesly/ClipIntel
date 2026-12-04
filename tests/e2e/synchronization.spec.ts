import {test,expect,type Page} from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import {spawn,type ChildProcess as Process} from 'node:child_process';

const root=process.cwd(),run=process.env.CLIPINTEL_TEST_ROOT!;
const webOrigin=process.env.CLIPINTEL_TEST_WEB_ORIGIN??'http://127.0.0.1:3113';
const apiOrigin=process.env.CLIPINTEL_TEST_API_ORIGIN??'http://127.0.0.1:8873';
const data=path.join(run,'synchronization-data'),control=path.join(run,'synchronization-control.json');
const build=JSON.parse(fs.readFileSync(path.join(root,'.local/web-build.json'),'utf8'));
const env={...process.env,CLIPINTEL_E2E_DATA_ROOT:data,CLIPINTEL_E2E_CONTROL:control,
  CLIPINTEL_E2E_CLOCK_EPOCH:String(Date.now()/1000),CLIPINTEL_E2E_WEB_ORIGIN:webOrigin,
  CLIPINTEL_E2E_API_ORIGIN:apiOrigin,CLIPINTEL_BUILD_DIR:build.output,
  PYTHONPATH:[path.join(root,'apps/local-worker'),path.join(root,'tests/e2e')].join(path.delimiter),NEXT_TELEMETRY_DISABLED:'1'};
let worker:Process|undefined,web:Process|undefined;
function launch(exe:string,args:string[],label:string){
  const fd=fs.openSync(path.join(run,label+'.log'),'a');
  const child=spawn(exe,args,{cwd:root,env,windowsHide:true,stdio:['ignore',fd,fd]});fs.closeSync(fd);return child;
}
async function free(origin:string){
  const port=Number(new URL(origin).port);if([3000,8765].includes(port))throw Error('Production ports forbidden');
  await new Promise<void>((resolve,reject)=>{const probe=net.createServer();probe.once('error',reject);probe.listen(port,'127.0.0.1',()=>probe.close(()=>resolve()));});
}
async function ready(url:string,child:Process){
  for(let i=0;i<120;i++){if(child.exitCode!==null)throw Error('Owned isolated process exited');try{if((await fetch(url,{signal:AbortSignal.timeout(1000)})).ok)return;}catch{}await new Promise(r=>setTimeout(r,250));}
  throw Error('Isolated app unavailable');
}
async function stop(child?:Process){
  if(!child||child.exitCode!==null||child.signalCode!==null)return;
  await new Promise<void>((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('Owned process did not stop')),15000);child.once('exit',()=>{clearTimeout(timer);resolve();});child.kill();});
}
async function startWorker(){
  worker=launch(path.join(root,'.venv/Scripts/python.exe'),['-B','-m','uvicorn','fixture_worker:create_unconfigured_app','--factory','--host','127.0.0.1','--port',new URL(apiOrigin).port,'--no-access-log'],'synchronization-worker');
  await ready(apiOrigin+'/api/v1/health',worker);
}
async function unlock(page:Page){
  await expect(page.getByRole('heading',{name:'Unlock your workspace',exact:true})).toBeVisible();
  const token=JSON.parse(fs.readFileSync(path.join(data,'bootstrap.json'),'utf8')).token;
  await page.getByLabel('One-time code',{exact:true}).fill(token);await page.getByRole('button',{name:'Unlock workspace',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Discover',exact:true})).toBeVisible();
}
test.beforeAll(async()=>{
  if(!process.env.CLIPINTEL_E2E_SYNCHRONIZATION)throw Error('Use --synchronization isolated runner');
  await free(webOrigin);await free(apiOrigin);fs.writeFileSync(control,JSON.stringify({mode:'disabled'}));
  web=launch(process.execPath,[path.join(root,'node_modules/next/dist/bin/next'),'start',path.join(root,'apps/web'),'--hostname','127.0.0.1','--port',new URL(webOrigin).port],'synchronization-web');await ready(webOrigin,web);
});
test.afterAll(async()=>{await stop(web);await stop(worker);});
test.beforeEach(async()=>{await startWorker();});
test.afterEach(async()=>{await stop(worker);});

test('disabled sync and manual persistence after actual isolated restart',async({page})=>{
  await page.route('http://127.0.0.1:8765/api/v1/**',async route=>{
    if(!await page.evaluate(()=>navigator.onLine)){await route.abort('internetdisconnected');return;}
    const original=new URL(route.request().url());
    try{const response=await route.fetch({url:apiOrigin+original.pathname+original.search,maxRedirects:0,
      headers:{...route.request().headers(),host:new URL(apiOrigin).host}});await route.fulfill({response});}catch{await route.abort('connectionfailed').catch(()=>{});}
  });
  await page.goto(webOrigin+'/discover');await unlock(page);
  const sync=page.getByRole('region',{name:'Cloud synchronization',exact:true});
  await expect(sync).toBeVisible();await expect(sync.getByText('Disabled',{exact:true})).toBeVisible();
  await expect(sync.getByRole('button',{name:'Sync metadata now',exact:true})).toBeDisabled();
  await expect(sync).toContainText('Live overnight monitoring has not been verified');
  const defaultStatus=await(await page.request.get(apiOrigin+'/api/v1/synchronization/status')).json();
  expect(defaultStatus.state).toBe('disabled');expect(defaultStatus.live_enabled).toBe(false);
  const manual=page.getByRole('form',{name:'Add manual link'});
  await manual.getByLabel('Source link',{exact:true}).fill('https://example.com/synthetic-manual-review');
  await manual.getByLabel('Your title',{exact:true}).fill('Persistent manual record with disabled sync');
  await manual.getByRole('button',{name:'Save manual link',exact:true}).click();
  const saved=page.getByRole('article',{name:'Persistent manual record with disabled sync',exact:true});await expect(saved).toBeVisible();
  await stop(worker);await startWorker();await page.reload();await unlock(page);
  await expect(sync.getByText('Disabled',{exact:true})).toBeVisible();await expect(saved).toBeVisible();
  await page.context().setOffline(true);await sync.getByRole('button',{name:'Reload sync status',exact:true}).click();
  await expect(sync.getByRole('alert')).toContainText('Local service unavailable');
  await page.context().setOffline(false);await sync.getByRole('button',{name:'Reload sync status',exact:true}).click();
  await expect(sync.getByRole('alert')).toHaveCount(0);await expect(sync.getByText('Disabled',{exact:true})).toBeVisible();
  await expect(sync.locator('input[type="password"]')).toHaveCount(0);
});

test('labeled fixture presentation survives reload races, quota and cloud failures independently',async({page})=>{
  let presentation:'partial'|'paused'|'offline'|'rate-limited'|'slow'='partial';
  const fixture={state:'partial',fixture:true,revision:2,last_success:'2026-11-29T16:00:00Z',cloud_last_success:null,
    last_error:null,pending_ack:2,pending_config:1,live_enabled:false,gate_reasons:['cloud_activation_not_approved'],
    coverage:'Partial: synthetic response fixture, retained history gap'};
  const mutations:{path:string;body:unknown}[]=[];
  let releaseRefresh:(()=>void)|undefined;
  let notifyRefresh:(()=>void)|undefined;
  const refreshStarted=new Promise<void>(resolve=>{notifyRefresh=resolve;});
  await page.route('http://127.0.0.1:8765/api/v1/**',async route=>{
    if(!await page.evaluate(()=>navigator.onLine)){await route.abort('internetdisconnected');return;}
    const original=new URL(route.request().url());
    if(original.pathname.startsWith('/api/v1/synchronization/')){
      if(presentation==='offline'){await route.fulfill({status:503,json:{error:{code:'cloud_unavailable',message:'Synthetic presentation fixture: cloud unavailable.'}}});return;}
      if(original.pathname.endsWith('/refresh')&&presentation==='rate-limited'){
        await route.fulfill({status:429,json:{error:{code:'quota_exhausted',message:'Synthetic presentation fixture: quota exhausted; wait for reset.'}}});return;
      }
      if(original.pathname.endsWith('/pause')){
        const body=route.request().postDataJSON();mutations.push({path:original.pathname,body});presentation=body.paused?'paused':'partial';
      }
      if(original.pathname.endsWith('/refresh')&&presentation==='slow'){
        notifyRefresh?.();await new Promise<void>(resolve=>{releaseRefresh=resolve;});
      }
      await route.fulfill({json:{...fixture,state:presentation==='paused'?'paused':'partial',revision:presentation==='paused'?3:2}});return;
    }
    try{const response=await route.fetch({url:apiOrigin+original.pathname+original.search,maxRedirects:0,
      headers:{...route.request().headers(),host:new URL(apiOrigin).host}});await route.fulfill({response});}catch{await route.abort('connectionfailed').catch(()=>{});}
  });
  await page.goto(webOrigin+'/discover');await unlock(page);
  const sync=page.getByRole('region',{name:'Cloud synchronization',exact:true});
  const manual=page.getByRole('form',{name:'Add manual link'});
  await manual.getByLabel('Source link',{exact:true}).fill('https://example.com/synthetic-outage-review');
  await manual.getByLabel('Your title',{exact:true}).fill('Independent manual record during sync outage');
  await manual.getByRole('button',{name:'Save manual link',exact:true}).click();
  const saved=page.getByRole('article',{name:'Independent manual record during sync outage',exact:true});await expect(saved).toBeVisible();

  // These intercepted responses test presentation only; they do not claim a
  // cloud deployment, real remote pause, quota attempt or overnight discovery.
  await expect(sync.getByText('Fixture data',{exact:true})).toBeVisible();await expect(sync).toContainText('retained history gap');
  await expect(sync).toContainText('30 Nov 2026');
  // A parent workspace reload may finish before a pending control response.
  // Settling that obsolete response must release this section's busy state.
  presentation='slow';await sync.getByRole('button',{name:'Sync metadata now',exact:true}).click();await refreshStarted;
  const reloadStatus=page.waitForResponse(response=>response.url().endsWith('/api/v1/synchronization/status'));
  await page.getByRole('button',{name:'Reload local queue',exact:true}).click();await reloadStatus;
  releaseRefresh?.();
  await expect(sync.getByRole('button',{name:'Reload sync status',exact:true})).toBeEnabled();presentation='partial';
  const pause=sync.getByRole('button',{name:'Pause synchronization',exact:true});await pause.focus();await expect(pause).toBeFocused();await page.keyboard.press('Enter');
  await expect(sync.getByText('Paused locally',{exact:true})).toBeVisible();await expect(sync).toContainText('Remote pause is pending until acknowledged');
  expect(mutations[0].body).toEqual({paused:true,expected_revision:2});
  await sync.getByRole('button',{name:'Resume synchronization',exact:true}).click();
  await expect(sync.getByRole('button',{name:'Pause synchronization',exact:true})).toBeEnabled();
  presentation='rate-limited';await sync.getByRole('button',{name:'Sync metadata now',exact:true}).click();
  await expect(sync.getByRole('alert')).toContainText('quota exhausted');await expect(saved).toBeVisible();
  presentation='offline';await sync.getByRole('button',{name:'Reload sync status',exact:true}).click();
  await expect(sync.getByRole('alert')).toContainText('cloud unavailable');await expect(manual.getByRole('button',{name:'Save manual link'})).toBeEnabled();
  await page.setViewportSize({width:375,height:812});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
  await page.screenshot({path:path.join(run,'synchronization-mobile.png'),fullPage:true});
  await expect(sync.locator('input[type="password"]')).toHaveCount(0);
});
