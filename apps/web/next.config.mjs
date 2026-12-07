import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { validateArtifact } from '../../scripts/artifacts.mjs';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
if (!process.env.CLIPINTEL_BUILD_DIR) throw new Error('Use npm run build/dev/start or scripts/start-local.ps1.');
const output = validateArtifact(process.env.CLIPINTEL_BUILD_DIR);
export default {
  distDir: path.relative(path.join(root,'apps/web'),output),
  poweredByHeader: false,
  experimental: { cpus: 1 },
  turbopack: { root },
  async headers() {
    return [{source:'/:path*', headers:[
      {key:'Referrer-Policy',value:'no-referrer'},
      {key:'X-Content-Type-Options',value:'nosniff'},
      {key:'X-Frame-Options',value:'DENY'},
      {key:'Content-Security-Policy',value:"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self' http://127.0.0.1:8765; media-src 'self' http://127.0.0.1:8765; img-src 'self' data:; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"}
    ]}];
  }
};
