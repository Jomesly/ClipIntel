// Use only the already-installed toolchain. No package manager or download.
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
const root = fileURLToPath(new URL('../', import.meta.url));
const result = spawnSync(process.execPath, ['node_modules/vitest/vitest.mjs', 'run', '--config', 'apps/cloud-monitor/vitest.config.ts', ...process.argv.slice(2)], { cwd: root, stdio: 'inherit', windowsHide: true });
process.exit(result.status ?? 1);
