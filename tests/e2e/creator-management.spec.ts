import {test,expect, type Page} from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import {spawn,type ChildProcess} from 'node:child_process';
const root=process.cwd();
const run=process.env.CLIPINTEL_TEST_ROOT!;
const data=path.join(run,'app-data');
const webBuild=JSON.parse(fs.readFileSync(path.join(root,'.local/web-build.json'),'utf8'));
let worker:ChildProcess, web:ChildProcess;
const environment={...process.env,CLIPINTEL_DATA_DIR:data,CLIPINTEL_API_ORIGIN:'http://127.0.0.1:8765',CLIPINTEL_WEB_ORIGIN:'http://127.0.0.1:3000',CLIPINTEL_BUILD_DIR:webBuild.output,PYTHONPATH:path.join(root,'apps/local-worker'),NEXT_TELEMETRY_DISABLED:'1'};
function launch(executable:string,args:string[],name:string){
  const fd=fs.openSync(path.join(run,name+'.log'),'a');
  const child=spawn(executable,args,{cwd:root,env:environment,stdio:['ignore',fd,fd],windowsHide:true});
  fs.closeSync(fd);
  return child;
}
async function ready(url:string,child:ChildProcess){
  for(let i=0;i<120;i++){
    if(child.exitCode!==null) throw new Error('Local process exited; inspect test logs.');
    try {if((await fetch(url)).ok)return;}catch{}
    await new Promise(resolve=>setTimeout(resolve,250));
  }
  throw new Error('Local process did not become ready.');
}
async function stop(child:ChildProcess){
  if(!child||child.exitCode!==null)return;
  await new Promise<void>(resolve=>{child.once('exit',()=>resolve());child.kill();});
}
async function startWorker(){
  worker=launch(path.join(root,'.venv/Scripts/python.exe'),['-B','-m','uvicorn','clipintel.api:create_local_app','--factory','--host','127.0.0.1','--port','8765','--no-access-log'],'worker');
  await ready('http://127.0.0.1:8765/api/v1/health',worker);
}
async function unlock(page:Page){
  await expect(page.getByRole('heading',{name:'Unlock your workspace'})).toBeVisible();
  const token=JSON.parse(fs.readFileSync(path.join(data,'bootstrap.json'),'utf8')).token;
  await page.getByLabel('One-time code').fill(token);
  await page.getByRole('button',{name:'Unlock workspace',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Creators',exact:true})).toBeVisible();
}
async function tab(page:Page,name:string){await page.getByRole('button',{name,exact:true}).click();}
async function createNamed(page:Page,collection:string,singular:string,name:string){
  await tab(page,collection);
  await page.getByRole('button',{name:'Add '+singular,exact:true}).click();
  await page.getByLabel('Name',{exact:true}).fill(name);
  await page.getByRole('button',{name:'Save '+singular,exact:true}).click();
  await expect(page.getByRole('heading',{name,exact:true})).toBeVisible();
}

test.beforeAll(async()=>{
  for(const url of ['http://127.0.0.1:3000','http://127.0.0.1:8765/api/v1/health']){
    let reachable=false;try{await fetch(url);reachable=true;}catch{}
    if(reachable)throw new Error('Test ports are occupied; do not stop unrelated processes.');
  }
  await startWorker();
  web=launch(process.execPath,[path.join(root,'node_modules/next/dist/bin/next'),'start',path.join(root,'apps/web'),'--hostname','127.0.0.1','--port','3000'],'web');
  await ready('http://127.0.0.1:3000',web);
});
test.afterAll(async()=>{await stop(web);await stop(worker);});

test('dynamic management, shared links, import/export and restart persistence',async({page,browserName})=>{
  await page.goto('/creators');
  await unlock(page);
  await expect(page.getByText('No creators yet.')).toBeVisible();
  await createNamed(page,'Platforms','platform','Fixture network');
  await expect(page.getByText('manual-only',{exact:true}).first()).toBeVisible();
  await createNamed(page,'Creators','creator','Fixture Alex');
  await createNamed(page,'Creators','creator','Fixture Bea');
  await createNamed(page,'Groups','group','Fixture collective');
  await createNamed(page,'Groups','group','Fixture second group');
  await tab(page,'Creators');
  const alex=page.getByRole('article').filter({has:page.getByRole('heading',{name:'Fixture Alex',exact:true})});
  await alex.getByRole('button',{name:'Edit',exact:true}).click();
  await page.getByLabel('Aliases').pressSequentially('Alex; A');
  await page.getByRole('group',{name:'Group memberships',exact:true}).getByLabel('Fixture collective',{exact:true}).check();
  await page.getByRole('group',{name:'Group memberships',exact:true}).getByLabel('Fixture second group',{exact:true}).check();
  await page.getByLabel('Primary storage group',{exact:true}).selectOption({label:'Fixture collective'});
  await page.getByLabel('Notes',{exact:true}).fill('Synthetic fixture only');
  await page.getByRole('button',{name:'Save creator',exact:true}).click();
  await alex.getByRole('button',{name:'Edit',exact:true}).click();
  await expect(page.getByLabel('Aliases')).toHaveValue('Alex; A');
  await page.getByRole('button',{name:'Cancel',exact:true}).click();
  await expect(alex.getByText('Folder: Fixture collective',{exact:true})).toBeVisible();
  for(let i=1;i<=3;i++){
    await tab(page,'Sources');
    await page.getByRole('button',{name:'Add source',exact:true}).click();
    await page.getByLabel('Source label',{exact:true}).fill('Fixture account '+i);
    await page.getByLabel('Source URL',{exact:true}).fill('https://example.com/fixture-'+i);
    await page.getByRole('group',{name:'Platform',exact:true}).getByLabel('Fixture network',{exact:true}).check();
    await page.getByRole('group',{name:'Linked creators',exact:true}).getByLabel('Fixture Alex',{exact:true}).check();
    if(i===1){
      await page.getByRole('group',{name:'Linked creators',exact:true}).getByLabel('Fixture Bea',{exact:true}).check();
      await page.getByRole('group',{name:'Linked groups',exact:true}).getByLabel('Fixture collective',{exact:true}).check();
    }
    await page.getByRole('button',{name:'Save source',exact:true}).click();
    await expect(page.getByRole('heading',{name:'Fixture account '+i,exact:true})).toBeVisible();
  }
  await tab(page,'Creators');
  await alex.getByText('Source links',{exact:false}).click();
  await expect(alex.getByText('Fixture account 3',{exact:true})).toBeVisible();
  await alex.getByRole('button',{name:'Pause',exact:true}).first().click();
  await expect(alex.getByText('Paused',{exact:true})).toBeVisible();
  await alex.getByRole('button',{name:'Detach Fixture account 1',exact:true}).click();
  await expect(alex.getByText('Fixture account 1',{exact:true})).toHaveCount(0);
  await tab(page,'Sources');
  await expect(page.getByRole('heading',{name:'Fixture account 1',exact:true})).toBeVisible();
  await page.getByRole('button',{name:'Add source',exact:true}).click();
  await page.getByLabel('Source label',{exact:true}).fill('Fixture group channel');
  await page.getByLabel('Source URL',{exact:true}).fill('https://example.com/group-only');
  await page.getByRole('group',{name:'Platform',exact:true}).getByLabel('Fixture network',{exact:true}).check();
  await page.getByRole('group',{name:'Linked groups',exact:true}).getByLabel('Fixture collective',{exact:true}).check();
  await page.getByRole('button',{name:'Save source',exact:true}).click();
  await expect(page.getByRole('heading',{name:'Fixture group channel',exact:true})).toBeVisible();
  await tab(page,'Import & export');
  const downloadPromise=page.waitForEvent('download');
  await page.getByRole('button',{name:'Export JSON',exact:true}).click();
  const download=await downloadPromise;
  const exported=path.join(run,'configuration.json');
  await download.saveAs(exported);
  const config=JSON.parse(fs.readFileSync(exported,'utf8'));
  expect(config.sources).toHaveLength(4);
  expect(config.creators).toHaveLength(2);
  await page.getByLabel('Import file',{exact:true}).setInputFiles(exported);
  await page.getByRole('button',{name:'Preview import',exact:true}).click();
  await expect(page.getByText('Existing identities need merge approval.')).toBeVisible();
  await expect(page.getByRole('button',{name:'Confirm import',exact:true})).toBeDisabled();
  await page.getByLabel('Allow merging existing identities').check();
  await page.getByRole('button',{name:'Preview import',exact:true}).click();
  await page.getByRole('button',{name:'Confirm import',exact:true}).click();
  await expect(page.getByRole('status')).toContainText('Imported');
  await tab(page,'Creators');
  await page.screenshot({path:path.join(run,'desktop.png'),fullPage:true});
  await stop(worker);
  await startWorker();
  await page.reload();
  await unlock(page);
  await expect(page.getByRole('heading',{name:'Fixture Alex',exact:true})).toBeVisible();
  await tab(page,'Sources');
  await expect(page.getByRole('heading',{name:'Fixture group channel',exact:true})).toBeVisible();
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:path.join(run,'mobile.png'),fullPage:true});
  expect(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth)).toBe(true);
  await page.keyboard.press('Tab');
  expect(await page.evaluate(()=>document.activeElement?.tagName)).not.toBe('BODY');
  await page.context().setOffline(true);
  await page.getByRole('button',{name:'Refresh',exact:true}).click();
  await expect(page.getByRole('alert').filter({hasText:'Local service unavailable'})).toBeVisible();
  await page.context().setOffline(false);
  fs.writeFileSync(path.join(run,'evidence.json'),JSON.stringify({browser:browserName,version:page.context().browser()?.version(),sources:config.sources.length,creators:config.creators.length,restarted:true,fixture_only:true},null,2));
});
