import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import { root,createArtifacts,validateArtifact } from './artifacts.mjs';
const command = process.argv[2];
if (!['dev','build','start'].includes(command)) throw new Error('Choose dev, build or start.');
const pointer = path.join(root,'.local','web-build.json');
const run = command==='start' ? validateArtifact(JSON.parse(fs.readFileSync(pointer,'utf8')).run) : createArtifacts('web-'+command);
const output = path.join(run,'next');
const env = {...process.env,NEXT_TELEMETRY_DISABLED:'1',CLIPINTEL_BUILD_DIR:output,TMP:run,TEMP:run};
const args = [path.join(root,'node_modules/next/dist/bin/next'),command];
if (command==='build') args.push('--webpack');
else args.push('--hostname','127.0.0.1','--port','3000');
const child = spawn(process.execPath,args,{cwd:path.join(root,'apps/web'),env,stdio:'inherit',windowsHide:true});
child.on('exit',code=>{
  if (command==='build' && code===0) fs.writeFileSync(pointer,JSON.stringify({run,output},null,2));
  process.exitCode=code??1;
});
for (const signal of ['SIGINT','SIGTERM']) process.on(signal,()=>child.kill());
