import {test,expect,type Page} from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import {spawn,type ChildProcess as Process} from 'node:child_process';

const root=process.cwd(),run=process.env.CLIPINTEL_TEST_ROOT!;
const webOrigin=process.env.CLIPINTEL_TEST_WEB_ORIGIN??'http://127.0.0.1:3111';
const apiOrigin=process.env.CLIPINTEL_TEST_API_ORIGIN??'http://127.0.0.1:8871';
const data=path.join(run,'youtube-manual-data'),control=path.join(run,'youtube-control.json');
const build=JSON.parse(fs.readFileSync(path.join(root,'.local/web-build.json'),'utf8'));
let worker:Process|undefined,web:Process|undefined,csrf='';
let fixture=false;
let firstStart=true;
const env={...process.env,CLIPINTEL_E2E_DATA_ROOT:data,CLIPINTEL_E2E_CONTROL:control,
  CLIPINTEL_E2E_CLOCK_EPOCH:String(Date.now()/1000),CLIPINTEL_E2E_WEB_ORIGIN:webOrigin,
  CLIPINTEL_E2E_API_ORIGIN:apiOrigin,CLIPINTEL_BUILD_DIR:build.output,
  PYTHONPATH:[path.join(root,'apps/local-worker'),path.join(root,'tests/e2e')].join(path.delimiter),NEXT_TELEMETRY_DISABLED:'1'};
function launch(exe:string,args:string[],label:string){
  const fd=fs.openSync(path.join(run,label+'.log'),'a');
  const child=spawn(exe,args,{cwd:root,env,windowsHide:true,stdio:['ignore',fd,fd]});fs.closeSync(fd);return child;
}
async function free(origin:string){
  const port=Number(new URL(origin).port);if([3000,8765].includes(port))throw Error('Production ports forbidden');
  await new Promise<void>((resolve,reject)=>{const probe=net.createServer();probe.once('error',reject);probe.listen(port,'127.0.0.1',()=>probe.close(()=>resolve()));});
}
async function ready(url:string,child:Process){
  for(let i=0;i<120;i++){if(child.exitCode!==null)throw Error('Isolated process exited');try{if((await fetch(url,{signal:AbortSignal.timeout(1000)})).ok)return;}catch{}await new Promise(r=>setTimeout(r,250));}
  throw Error('Isolated app unavailable');
}
async function stop(child?:Process){
  if(!child||child.exitCode!==null)return;
  await new Promise<void>((resolve,reject)=>{const timer=setTimeout(()=>reject(Error('Owned process did not stop')),15000);child.once('exit',()=>{clearTimeout(timer);resolve();});child.kill();});
}
async function start(){
  const factory=fixture?'fixture_worker:create_youtube_fixture_app':firstStart?'fixture_worker:create_expired_twitch_fixture_app':'fixture_worker:create_unconfigured_app';firstStart=false;
  worker=launch(path.join(root,'.venv/Scripts/python.exe'),['-B','-m','uvicorn',factory,'--factory','--host','127.0.0.1','--port',new URL(apiOrigin).port,'--no-access-log'],'youtube-worker');
  await ready(apiOrigin+'/api/v1/health',worker);
}
async function unlock(page:Page){
  await expect(page.getByRole('heading',{name:'Unlock your workspace',exact:true})).toBeVisible();
  const token=JSON.parse(fs.readFileSync(path.join(data,'bootstrap.json'),'utf8')).token;
  await page.getByLabel('One-time code',{exact:true}).fill(token);await page.getByRole('button',{name:'Unlock workspace',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Discover',exact:true})).toBeVisible();
  csrf=(await(await page.request.get(apiOrigin+'/api/v1/session')).json()).csrf_token;
}
async function mutate(page:Page,resource:string,body:unknown){
  return page.request.post(apiOrigin+'/api/v1'+resource,{data:body,headers:{Origin:webOrigin,'X-CSRF-Token':csrf}});
}
async function create(page:Page,kind:string,body:unknown){const r=await mutate(page,'/'+kind,body);expect(r.ok(),await r.text()).toBeTruthy();return r.json();}
test.beforeAll(async()=>{
  if(!process.env.CLIPINTEL_E2E_YOUTUBE_MANUAL)throw Error('Use --youtube-manual isolated runner');
  await free(webOrigin);await free(apiOrigin);fs.writeFileSync(control,JSON.stringify({mode:'normal'}));await start();
  web=launch(process.execPath,[path.join(root,'node_modules/next/dist/bin/next'),'start',path.join(root,'apps/web'),'--hostname','127.0.0.1','--port',new URL(webOrigin).port],'youtube-web');await ready(webOrigin,web);
});
test.afterAll(async()=>{await stop(web);await stop(worker);});
test('key-free manual intake, YouTube fixtures and actual restart preserve independent records',async({page})=>{
  let uiResponseFixture=false;
  await page.route('http://127.0.0.1:8765/api/v1/**',async route=>{
    if(!await page.evaluate(()=>navigator.onLine)){await route.abort('internetdisconnected');return;}
    const original=new URL(route.request().url());
    if(uiResponseFixture&&original.pathname==='/api/v1/discovery/youtube/refresh'){
      await route.fulfill({status:429,json:{error:{code:'quota_exhausted',message:'Fixture quota exhausted; wait for Pacific reset.'}}});return;
    }
    if(uiResponseFixture&&original.pathname==='/api/v1/discovery/youtube/runs'){
      await route.fulfill({json:{items:[{id:'ui-response-fixture',outcome:'partial',fixture:true,coverage:'gap: synthetic response fixture',error_code:'quota_exceeded'}],total:1}});return;
    }
    try{const response=await route.fetch({url:apiOrigin+original.pathname+original.search,maxRedirects:0,
      headers:{...route.request().headers(),host:new URL(apiOrigin).host}});await route.fulfill({response});}catch{await route.abort('connectionfailed').catch(()=>{});}
  });
  await page.goto(webOrigin+'/discover');await unlock(page);
  await expect(page.getByText('ProtectedFixtureName',{exact:true})).toHaveCount(0);
  const form=page.getByRole('form',{name:'Add manual link'});
  await expect(page.getByRole('heading',{name:'Manual links & selections'})).toBeVisible();
  await form.getByLabel('Source link',{exact:true}).fill('https://youtu.be/ManualVid01');
  await form.getByLabel('Your title',{exact:true}).fill('My independent manual selection');
  await form.getByLabel('Start timestamp (seconds)',{exact:true}).fill('0');
  await form.getByLabel('End timestamp (seconds)',{exact:true}).fill('30');
  await form.getByRole('button',{name:'Save manual link',exact:true}).click();
  const manual=page.getByRole('article',{name:'My independent manual selection',exact:true});
  await expect(manual).toBeVisible();await expect(manual.getByText(/UNKNOWN/).first()).toBeVisible();
  expect((await(await page.request.get(apiOrigin+'/api/v1/integrations')).json()).items.find((x:{namespace:string})=>x.namespace==='twitch').source_bindings).toEqual([]);
  await manual.getByText('Add timestamp selection',{exact:true}).click();
  const selection=manual.getByRole('form',{name:'Add timestamp selection'});
  await selection.getByLabel('Start timestamp (seconds)',{exact:true}).fill('45');
  await selection.getByRole('button',{name:'Save timestamp selection'}).click();
  await expect(manual.getByText(/45/).first()).toBeVisible();
  await form.getByLabel('Source link',{exact:true}).fill('https://www.youtube.com/watch?v=ManualVid01');
  await form.getByLabel('Your title',{exact:true}).fill('Conflicting duplicate');
  await form.getByRole('button',{name:'Save manual link',exact:true}).click();
  await expect(page.getByRole('alert').filter({hasText:/exists with different details/i}).first()).toBeVisible();
  const group=await create(page,'groups',{display_name:'Synthetic video group'});
  const creator=await create(page,'creators',{display_name:'Synthetic video creator',group_ids:[group.id]});
  const platform=await create(page,'platforms',{display_name:'Configurable video provider',adapter_key:'youtube'});
  const sources=[];
  for(let i=1;i<=3;i++)sources.push(await create(page,'sources',{platform_id:platform.id,label:'Fixture video source '+i,
    url:'https://www.youtube.com/channel/UCfixture'+i,creator_ids:i<3?[creator.id]:[],group_ids:[group.id]}));
  await stop(worker);fixture=true;await start();await page.reload();await unlock(page);
  for(const source of sources){
    const p=await mutate(page,'/discovery/bindings/preview',{source_id:source.id,expected_revision:source.revision});expect(p.ok(),await p.text()).toBeTruthy();
    const preview=await p.json();const c=await mutate(page,'/discovery/bindings/confirm',{preview_id:preview.preview_id,digest:preview.digest,expected_revision:source.revision,enabled:true});expect(c.ok(),await c.text()).toBeTruthy();
  }
  const resumed=await page.request.patch(apiOrigin+'/api/v1/discovery/settings',{data:{expected_revision:1,patch:{paused:false}},headers:{Origin:webOrigin,'X-CSRF-Token':csrf}});expect(resumed.ok()).toBeTruthy();
  const refresh=await mutate(page,'/discovery/youtube/refresh',{});expect(refresh.status()).toBe(202);
  await expect.poll(async()=>{const result=await page.request.get(apiOrigin+'/api/v1/discovery/videos');return (await result.json()).total;},{timeout:45000}).toBe(6);
  await page.getByRole('button',{name:'Reload local queue',exact:true}).click();
  await expect(page.getByRole('heading',{name:'YouTube uploads',exact:true})).toBeVisible();
  await expect(page.getByText('Fixture upload 1 A',{exact:true})).toBeVisible();
  await expect(page.getByText('Fixture data').first()).toBeVisible();
  await expect(manual).toBeVisible();
  const video=page.getByRole('article',{name:'Fixture upload 1 A',exact:true});
  const original=video.getByRole('link',{name:'Original source'});
  const originalUrl=await original.getAttribute('href');
  expect(originalUrl).toBe('https://www.youtube.com/watch?v=Fix0000001A');
  // Intercept the explicitly opened original: this exercises navigation without
  // sending a request to the real provider or pretending to verify playback.
  await page.context().route('https://www.youtube.com/**',route=>route.fulfill({contentType:'text/html',body:'Synthetic original-link navigation fixture'}));
  await original.focus();await expect(original).toBeFocused();
  const popupEvent=page.waitForEvent('popup');await page.keyboard.press('Enter');const popup=await popupEvent;
  await expect(popup).toHaveURL(originalUrl!);await popup.close();
  await page.context().unroute('https://www.youtube.com/**');
  await video.getByRole('button',{name:'Select timestamps',exact:true}).click();
  await expect(form.getByLabel('Source link',{exact:true})).toHaveValue(originalUrl!);
  await expect(form.getByLabel('Your title',{exact:true})).toHaveValue('');
  await expect(form.getByLabel('Start timestamp (seconds)',{exact:true})).toHaveValue('');
  await page.getByRole('button',{name:'Pause monitoring',exact:true}).click();
  await expect(page.getByRole('button',{name:'Refresh YouTube sources',exact:true})).toBeDisabled();
  await page.getByRole('button',{name:'Resume monitoring',exact:true}).click();
  await expect(page.getByRole('button',{name:'Refresh YouTube sources',exact:true})).toBeEnabled();
  // Clearly labeled response fixtures cover error/partial presentation. Actual
  // quota accounting and retry/recovery are covered by backend fixture tests.
  uiResponseFixture=true;
  await page.getByRole('button',{name:'Refresh YouTube sources',exact:true}).click();
  const uploads=page.getByRole('region',{name:'YouTube uploads',exact:true});
  await expect(uploads.getByRole('status')).toContainText('Fixture quota exhausted');
  await page.getByRole('button',{name:'Reload YouTube videos',exact:true}).click();
  await uploads.getByText('YouTube monitoring runs',{exact:true}).click();
  await expect(uploads.getByText('partial',{exact:true})).toBeVisible();
  await expect(uploads.getByText('Coverage: gap: synthetic response fixture',{exact:true})).toBeVisible();
  await expect(uploads.getByText('quota_exceeded',{exact:true})).toBeVisible();
  uiResponseFixture=false;
  await stop(worker);fixture=false;await start();await page.reload();await unlock(page);
  await expect(manual).toBeVisible();await expect(page.getByText('Fixture upload 1 A',{exact:true})).toBeVisible();
  const persisted=await(await page.request.get(apiOrigin+'/api/v1/discovery/videos')).json();
  expect(persisted.total).toBe(6);expect(persisted.items.every((x:{fixture:boolean;highlight_state:string})=>x.fixture&&x.highlight_state==='not-selected')).toBeTruthy();
  await page.setViewportSize({width:390,height:844});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth)).toBeTruthy();
  await page.screenshot({path:path.join(run,'youtube-manual-mobile.png'),fullPage:true});
  await page.context().setOffline(true);await page.getByRole('button',{name:'Reload local queue',exact:true}).click();
  await expect(page.getByText(/Local service unavailable/).first()).toBeVisible();await page.context().setOffline(false);
});
