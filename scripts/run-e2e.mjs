import path from 'node:path';
import fs from 'node:fs';
import { spawn } from 'node:child_process';
import { root,createArtifacts } from './artifacts.mjs';
const run = createArtifacts('playwright');
const args=process.argv.slice(2);
const discovery=args.includes('--discovery');
const managementIsolated=args.includes('--management-isolated');
const youtubeManual=args.includes('--youtube-manual');
const synchronization=args.includes('--synchronization');
const localMedia=args.includes('--local-media');
if([discovery,managementIsolated,youtubeManual,synchronization,localMedia].filter(Boolean).length>1)throw new Error('Choose one isolated scenario per run.');
const testArgs=args.filter(value=>!['--discovery','--management-isolated','--youtube-manual','--synchronization','--local-media'].includes(value));
const fixtureEnvironment={};
if(discovery||managementIsolated||youtubeManual||synchronization||localMedia){
  const readPort=(name,fallback)=>{
    const value=Number(process.env[name]??fallback);
    if(!Number.isInteger(value)||value<1024||value>65535||[3000,8765].includes(value))throw new Error(`${name} must be a dedicated loopback test port, not 3000 or 8765.`);
    return value;
  };
  const webPort=readPort('CLIPINTEL_DISCOVERY_WEB_PORT',localMedia?3119:synchronization?3113:youtubeManual?3111:discovery?3107:3109);
  const apiPort=readPort('CLIPINTEL_DISCOVERY_API_PORT',localMedia?8879:synchronization?8873:youtubeManual?8871:discovery?8867:8869);
  if(webPort===apiPort)throw new Error('Discovery test ports must differ.');
  const webOrigin=`http://127.0.0.1:${webPort}`,apiOrigin=`http://127.0.0.1:${apiPort}`;
  Object.assign(fixtureEnvironment,{CLIPINTEL_TEST_WEB_ORIGIN:webOrigin,CLIPINTEL_TEST_API_ORIGIN:apiOrigin});
  if(localMedia){
    fixtureEnvironment.CLIPINTEL_E2E_LOCAL_MEDIA='1';
    testArgs.unshift('tests/e2e/local-media.spec.ts');
  }else if(synchronization){
    fixtureEnvironment.CLIPINTEL_E2E_SYNCHRONIZATION='1';
    testArgs.unshift('tests/e2e/synchronization.spec.ts');
  }else if(youtubeManual){
    fixtureEnvironment.CLIPINTEL_E2E_YOUTUBE_MANUAL='1';
    testArgs.unshift('tests/e2e/youtube-manual-discovery.spec.ts');
  }else if(discovery){
    fixtureEnvironment.CLIPINTEL_E2E_DISCOVERY='1';
    testArgs.unshift('tests/e2e/twitch-discovery.spec.ts');
  }else{
    // Keep the original approved regression scenario unchanged on disk. Adapt
    // its fixed test origins in a disposable copy, preserving every assertion.
    const generated=path.join(run,'specs');fs.mkdirSync(generated);
    let source=fs.readFileSync(path.join(root,'tests/e2e/creator-management.spec.ts'),'utf8')
      .replaceAll('http://127.0.0.1:8765',apiOrigin).replaceAll('http://127.0.0.1:3000',webOrigin)
      .replaceAll("'--port','8765'",`'--port','${apiPort}'`).replaceAll("'--port','3000'",`'--port','${webPort}'`);
    const marker="test('dynamic management, shared links, import/export and restart persistence',async({page,browserName})=>{";
    if(!source.includes(marker))throw new Error('Management scenario changed; review the isolated runner adaptation before continuing.');
    source=source.replace(marker,marker+`\n  await page.route('http://127.0.0.1:8765/api/v1/**',async route=>{\n    if(!await page.evaluate(()=>navigator.onLine)){await route.abort('internetdisconnected');return;}\n    const original=new URL(route.request().url());\n    try{\n      const response=await route.fetch({url:'${apiOrigin}'+original.pathname+original.search,maxRedirects:0,headers:{...route.request().headers(),host:'127.0.0.1:${apiPort}'}});\n      await route.fulfill({response});\n    }catch{await route.abort('connectionfailed').catch(()=>{});}\n  });`);
    fs.writeFileSync(path.join(generated,'creator-management.spec.ts'),source,{flag:'wx'});
    fixtureEnvironment.CLIPINTEL_TEST_SPEC_DIR=generated;
    testArgs.unshift('creator-management.spec.ts');
  }
}
const child = spawn(process.execPath,[path.join(root,'node_modules/@playwright/test/cli.js'),'test',...testArgs],{
  cwd:root,stdio:'inherit',windowsHide:true,
  env:{...process.env,...fixtureEnvironment,CLIPINTEL_TEST_ROOT:run,TEMP:run,TMP:run,PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD:'1',NEXT_TELEMETRY_DISABLED:'1'}
});
child.on('exit',code=>{console.log(`Test artifacts: ${run}`);process.exitCode=code??1;});
for(const signal of ['SIGINT','SIGTERM']) process.on(signal,()=>child.kill());
