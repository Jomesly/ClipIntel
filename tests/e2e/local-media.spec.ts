import {test,expect,type Page} from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import net from 'node:net';
import {spawn,type ChildProcess} from 'node:child_process';

const root=process.cwd(),run=process.env.CLIPINTEL_TEST_ROOT!;
const webOrigin=process.env.CLIPINTEL_E2E_WEB_ORIGIN??'http://127.0.0.1:3119';
const apiOrigin=process.env.CLIPINTEL_E2E_API_ORIGIN??'http://127.0.0.1:8879';
const data=path.join(run,'local-media-data');
const build=JSON.parse(fs.readFileSync(path.join(root,'.local/web-build.json'),'utf8'));
let worker:ChildProcess|undefined,web:ChildProcess|undefined;
const env={...process.env,CLIPINTEL_E2E_DATA_ROOT:data,CLIPINTEL_E2E_CONTROL:path.join(run,'unused-media-control.json'),CLIPINTEL_E2E_WEB_ORIGIN:webOrigin,CLIPINTEL_E2E_API_ORIGIN:apiOrigin,
  CLIPINTEL_E2E_CLOCK_EPOCH:String(Date.now()/1000),CLIPINTEL_BUILD_DIR:build.output,PYTHONPATH:[path.join(root,'apps/local-worker'),path.join(root,'tests/e2e')].join(path.delimiter),NEXT_TELEMETRY_DISABLED:'1'};

async function free(origin:string){
  const port=Number(new URL(origin).port);if([3000,8765].includes(port))throw Error('Production ports are forbidden for this scenario.');
  await new Promise<void>((resolve,reject)=>{const server=net.createServer();server.once('error',reject);server.listen(port,'127.0.0.1',()=>server.close(()=>resolve()));});
}
function launch(exe:string,args:string[],name:string){
  const fd=fs.openSync(path.join(run,name+'.log'),'a');const child=spawn(exe,args,{cwd:root,env,windowsHide:true,stdio:['ignore',fd,fd]});fs.closeSync(fd);return child;
}
async function ready(url:string,child:ChildProcess){
  for(let i=0;i<120;i++){if(child.exitCode!==null)throw new Error(`Isolated ${url} process exited.`);try{if((await fetch(url,{signal:AbortSignal.timeout(1000)})).ok)return;}catch{}await new Promise(resolve=>setTimeout(resolve,250));}
  throw new Error('Isolated app did not become ready.');
}
async function stop(child?:ChildProcess){
  if(!child||child.exitCode!==null)return;await new Promise<void>((resolve,reject)=>{const timer=setTimeout(()=>reject(new Error('Owned test process did not stop.')),15000);child.once('exit',()=>{clearTimeout(timer);resolve();});child.kill();});
}
async function startWorker(){
  worker=launch(path.join(root,'.venv/Scripts/python.exe'),['-B','-m','uvicorn','fixture_worker:create_media_fixture_app','--factory','--host','127.0.0.1','--port',new URL(apiOrigin).port,'--no-access-log'],'local-media-worker');
  await ready(apiOrigin+'/api/v1/health',worker);
}
async function unlock(page:Page){
  await expect(page.getByRole('heading',{name:'Unlock your workspace'})).toBeVisible();
  const token=JSON.parse(fs.readFileSync(path.join(data,'bootstrap.json'),'utf8')).token;
  await page.getByLabel('One-time code').fill(token);await page.getByRole('button',{name:'Unlock workspace'}).click();
  await expect(page.getByRole('heading',{name:'Library & review'})).toBeVisible();
}

test.beforeAll(async()=>{
  if(!process.env.CLIPINTEL_E2E_LOCAL_MEDIA)throw new Error('Use npm run test:e2e -- --local-media.');
  await free(webOrigin);await free(apiOrigin);await startWorker();
  web=launch(process.execPath,[path.join(root,'node_modules/next/dist/bin/next'),'start',path.join(root,'apps/web'),'--hostname','127.0.0.1','--port',new URL(webOrigin).port],'local-media-web');
  await ready(webOrigin,web);
});
test.afterAll(async()=>{await stop(web);await stop(worker);});

test('authorized fixture import, Verify review, restart persistence and external final validation',async({page,browserName})=>{
  const consoleErrors:string[]=[];page.on('pageerror',error=>consoleErrors.push(error.message));page.on('console',message=>{if(message.type()==='error'&&!message.text().includes('server responded with a status of 401 (Unauthorized)')&&!message.text().includes('net::ERR_CONNECTION_FAILED'))consoleErrors.push(message.text());});
  const badResponses:string[]=[];page.on('response',response=>{if(response.status()>=400&&!(response.status()===401&&(response.url().endsWith('/api/v1/session')||response.url().includes('/media/assets/'))))badResponses.push(`${response.status()} ${response.url()}`);});
  await page.route('http://127.0.0.1:8765/api/v1/**',async route=>{
    const original=new URL(route.request().url());
    try{const response=await route.fetch({url:apiOrigin+original.pathname+original.search,maxRedirects:0,headers:{...route.request().headers(),host:new URL(apiOrigin).host}});await route.fulfill({response});}
    catch{await route.abort('connectionfailed').catch(()=>{});}
  });
  await page.goto(webOrigin+'/library');await unlock(page);
  await expect(page.getByText('Local media ready')).toBeVisible();
  await expect(page.getByLabel('Import profile')).toContainText('Synthetic local fixture · ready');
  await page.getByLabel('End time · ms').fill('1500');
  await page.getByRole('button',{name:'Import and cut draft'}).click();
  const job=page.locator('.media-job');await expect(job).toContainText('succeeded',{timeout:60000});
  const clip=page.locator('.media-record').filter({hasText:'Synthetic Media Group'}).first();
  await expect(clip).toBeVisible({timeout:30000});await expect(clip.getByText('Fixture media')).toBeVisible();
  await clip.getByLabel('Watched the clip').check();await clip.getByLabel('Checked surrounding context').check();await clip.getByLabel('Checked captions').check();
  await clip.getByRole('button',{name:'Save review'}).click();await expect(page.getByText('Review saved. Organizer status and rights are unchanged.')).toBeVisible();

  await stop(worker);await startWorker();await page.reload();await unlock(page);
  await expect(page.getByText('Local media ready')).toBeVisible();
  const persisted=page.locator('.media-record').first();
  await expect(persisted.getByLabel('Watched the clip')).toBeChecked();
  await expect(persisted.getByLabel('Checked surrounding context')).toBeChecked();
  await persisted.getByRole('button',{name:'Find final files'}).click();
  await expect(persisted.getByRole('button',{name:'Validate final'})).toBeVisible();
  await persisted.getByRole('button',{name:'Validate final'}).click();
  await expect(page.getByText('Final output passed local media validation. Organizer status remains unknown.')).toBeVisible({timeout:30000});
  await expect(page.getByText('Final output validated')).toBeVisible();
  await page.screenshot({path:path.join(run,'local-media-desktop.png'),fullPage:true});
  await page.setViewportSize({width:390,height:844});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await page.screenshot({path:path.join(run,'local-media-mobile.png'),fullPage:true});
  await page.keyboard.press('Tab');expect(await page.evaluate(()=>document.activeElement?.tagName)).not.toBe('BODY');
  expect(consoleErrors).toEqual([]);expect(badResponses).toEqual([]);
  fs.writeFileSync(path.join(run,'local-media-evidence.json'),JSON.stringify({browser:browserName,version:page.context().browser()?.version(),fixture_only:true,worker_restarted:true,review_persisted:true,final_validated:true,console_errors:consoleErrors.length,http_errors:badResponses.length},null,2));
});
