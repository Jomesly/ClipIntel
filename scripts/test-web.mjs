import path from 'node:path';
import {spawn} from 'node:child_process';
import {root,createArtifacts} from './artifacts.mjs';
const run=createArtifacts('vitest');
const child=spawn(process.execPath,[path.join(root,'node_modules/vitest/vitest.mjs'),'run','--maxWorkers=1','--no-cache',...process.argv.slice(2)],{
  cwd:path.join(root,'apps/web'),windowsHide:true,stdio:'inherit',env:{...process.env,TEMP:run,TMP:run}
});
child.on('exit',code=>{process.exitCode=code??1;});
for(const signal of ['SIGINT','SIGTERM']) process.on(signal,()=>child.kill());
