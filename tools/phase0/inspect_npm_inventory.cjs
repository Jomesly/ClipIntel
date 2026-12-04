// Read a lockfile and public registry metadata. No package archives or install scripts.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');

const root = path.resolve(__dirname, '../..');
const lockBytes = fs.readFileSync(path.join(root, 'package-lock.json'));
const lock = JSON.parse(lockBytes);
const entries = Object.entries(lock.packages).filter(([key, value]) => key.includes('node_modules/') && !value.link);
const nameOf = (key, value) => value.name || key.split('node_modules/').at(-1);
const targetAllowed = (values, target) => !values || (!values.includes('!' + target) &&
  (!values.some(value => !value.startsWith('!')) || values.includes(target) || values.includes('any')));

async function main() {
  const specs = new Map(entries.map(([key, value]) => [nameOf(key, value) + '@' + value.version,
    {name: nameOf(key, value), version: value.version}]));
  const queue = [...specs.values()];
  const metadata = new Map();
  async function worker() {
    while (queue.length) {
      const item = queue.shift();
      const url = 'https://registry.npmjs.org/' + encodeURIComponent(item.name) + '/' + item.version;
      const response = await fetch(url, {signal: AbortSignal.timeout(30000)});
      if (!response.ok) throw new Error(`${item.name}@${item.version}: HTTP ${response.status}`);
      const body = await response.json();
      metadata.set(item.name + '@' + item.version, {body, url});
    }
  }
  await Promise.all(Array.from({length: 8}, worker));
  const packages = entries.map(([location, item]) => {
    const name = nameOf(location, item);
    const {body, url} = metadata.get(name + '@' + item.version);
    // Bundled children are covered by the containing archive's integrity value.
    if (!item.inBundle && item.integrity !== body.dist?.integrity) throw new Error('Lock/registry integrity mismatch: ' + name);
    let onTarget = targetAllowed(body.os, 'win32') && targetAllowed(body.cpu, 'x64');
    let ancestor = location;
    while (ancestor.includes('/node_modules/')) {
      ancestor = ancestor.slice(0, ancestor.lastIndexOf('/node_modules/'));
      const parent = lock.packages[ancestor];
      if (parent && !parent.link && ancestor.includes('node_modules/')) {
        const parentMetadata = metadata.get(nameOf(ancestor, parent) + '@' + parent.version).body;
        onTarget &&= targetAllowed(parentMetadata.os, 'win32') && targetAllowed(parentMetadata.cpu, 'x64');
      }
    }
    return {name, version: item.version, location, optional: !!item.optional, bundled: !!item.inBundle,
      windows_x64_eligible: onTarget, license: body.license || item.license || null,
      engines: body.engines || null, deprecated: body.deprecated || null,
      unpacked_bytes: body.dist?.unpackedSize ?? null,
      integrity: item.integrity || null, integrity_scope: item.inBundle ? 'containing bundle archive' : 'own archive',
      archive_url: item.resolved || null, metadata_url: url,
      lifecycle_scripts: Object.fromEntries(Object.entries(body.scripts || {})
        .filter(([key]) => ['preinstall', 'install', 'postinstall'].includes(key))),
      dependencies: body.dependencies || {}, optional_dependencies: body.optionalDependencies || {},
      peer_dependencies: body.peerDependencies || {}, peer_dependencies_meta: body.peerDependenciesMeta || {}};
  }).sort((a, b) => a.location.localeCompare(b.location));
  const eligible = packages.filter(item => item.windows_x64_eligible);
  const report = {captured_utc: new Date().toISOString(), target: 'Windows x64 / Node 24.21.0 / npm 11.10.0',
    method: 'Registry JSON only. Lock generated with package-lock-only and ignore-scripts. No archives downloaded or dependencies installed.',
    package_lock_sha256: crypto.createHash('sha256').update(lockBytes).digest('hex'),
    lock_entries: packages.length, unique_name_versions: specs.size,
    windows_x64_eligible_entries: eligible.length,
    windows_x64_unpacked_bytes: eligible.reduce((sum, item) => sum + (item.bundled ? 0 : item.unpacked_bytes || 0), 0),
    unknown_sizes: eligible.filter(item => !item.bundled && item.unpacked_bytes === null).map(item => item.name + '@' + item.version),
    license_summary: [...new Set(eligible.map(item => typeof item.license === 'string' ? item.license : JSON.stringify(item.license)))].sort(),
    lifecycle_scripts_skipped: eligible.filter(item => Object.keys(item.lifecycle_scripts).length)
      .map(item => ({name: item.name, version: item.version, scripts: item.lifecycle_scripts})),
    deprecated: eligible.filter(item => item.deprecated).map(item => ({name: item.name, version: item.version, reason: item.deprecated})),
    estimate_note: 'Platform-eligible unpacked-size sum, not measured installed disk usage; may include optional descendants not ultimately installed and excludes NTFS allocation overhead, npm cache and build artifacts.',
    packages};
  fs.mkdirSync(path.join(root, 'docs/phase-1'), {recursive: true});
  fs.writeFileSync(path.join(root, 'docs/phase-1/npm-inventory.json'), JSON.stringify(report, null, 2) + '\n');
  const {packages: ignored, ...summary} = report;
  console.log(JSON.stringify(summary, null, 2));
}
main().catch(error => {console.error(error.message); process.exitCode = 1;});
