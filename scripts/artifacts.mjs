import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { randomUUID } from 'node:crypto';
export const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
export const artifactRoot = path.join(root,'.local','test-artifacts');
export function validateArtifact(target) {
  const full = path.resolve(target);
  if (!full.startsWith(artifactRoot+path.sep)) throw new Error('Generated output must be inside the approved test artifact root.');
  let current = full;
  while (current !== root) {
    if (fs.existsSync(current) && fs.lstatSync(current).isSymbolicLink()) throw new Error('Artifact path cannot use symlinks or junctions.');
    const next = path.dirname(current);
    if (next===current) throw new Error('Artifact path escaped workspace.');
    current=next;
  }
  return full;
}
export function createArtifacts(prefix) {
  const full = validateArtifact(path.join(artifactRoot,`${prefix}-${randomUUID()}`));
  fs.mkdirSync(full,{recursive:true});
  return full;
}
