# ClipIntel usage

ClipIntel currently manages configuration and discovery metadata. Media import, automatic highlight generation, editing and final exports remain unfinished. Automated fixture results do not establish live-provider access, permission to download/reuse footage, or overnight cloud monitoring.

## Start and stop

Run from the repository root with the locked dependencies already installed:

```powershell
npm.cmd run build
powershell -NoProfile -File scripts/start-local.ps1
```

Open <http://127.0.0.1:3000/creators>. Read the one-time `token` from the protected bootstrap file path printed by the launcher and enter it in the local page. It expires after five minutes and is consumed once. Sessions expire after eight hours or a worker restart. Never paste bootstrap codes or credentials into chat, source files or issues.

The dashboard uses port 3000 and the worker uses port 8765, both on `127.0.0.1`. Keep them private to the PC. The launcher refuses occupied ports. To load changed code, deliberately stop, rebuild and restart the application.

```powershell
powershell -NoProfile -File scripts/stop-local.ps1
```

Stopping preserves configuration and logs. There is no automatic Windows startup registration. Logs and generated builds stay in `.local/test-artifacts/` and are excluded from Git.

## Configuration and persistence

Private data defaults to `%LOCALAPPDATA%\ClipIntel`. An optional `-DataDirectory` launcher argument selects a dedicated private application-data directory. Keep it separate from the repository and visible media library; do not use a drive root or a general documents folder. The worker restricts access to the current Windows user and rejects linked data paths.

1. Add platform records, then groups and/or independent creators under **Creators & sources**. Creators can belong to several groups. Set a primary storage group where needed.
2. Add source accounts and associate each with its creators/groups. Multiple links from the same platform and shared group channels are supported. Reuse an existing source record for shared ownership.
3. Record acquisition and reuse permission evidence separately. UNKNOWN, denied or expired rights do not authorize acquisition. Registering a public URL does not establish its identity or permissions.
4. Use pause, detach or deactivate to retain configuration history. Concurrent stale changes return a conflict rather than silently overwriting another revision.
5. Use **Import & export** for JSON/CSV configuration transfers. Preview imports before confirmation; merging existing identities requires explicit review. The [synthetic CSV template](phase-1/import-template.csv) contains example records only.

SQLite persists configuration across restarts. Provider secrets use session-only entry in the current runtime; they must be re-entered after restarting the worker. Do not use the separate persistent credential-configuration script for this mode. No credentials are required for management or manual links.

For a complete private backup, stop the application before copying its dedicated application-data directory. Avoid copying only a live main SQLite file because uncheckpointed WAL data may be omitted. Restore into a new dedicated directory rather than overwriting existing data. Provider data in backups still has retention/use restrictions; a backup is not permission to reuse expired metadata. JSON/CSV exports contain configuration, not a complete discovery history.

## Manual links and discovery

Open <http://127.0.0.1:3000/discover>. **Manual links & selections** accepts public HTTPS links without provider credentials. Omit timestamps for a link, supply a start for a bookmark, or supply start/end for a bounded selection. The form uses seconds and stores integer milliseconds; zero is valid. These records survive worker restarts and remain link-only.

Twitch clip and YouTube uploads discovery require supported API access, confirmed source identities and applicable permissions/privacy/lifecycle readiness. Monitoring starts paused. The readiness view distinguishes blocked, failed, retrying and successful checks; an empty queue does not prove a source has no clips. Fixture badges identify synthetic records. Do not enable sources until live prerequisites are verified.

YouTube audiovisual downloading is disabled by default. yt-dlp and AutoClip are not installed/integrated by this checkpoint. Cloud components are not deployed; a powered-off PC cannot receive or process local video. Posting and campaign submission remain manual.

Stable folder labels survive creator/group renames. The intended media layout uses original discovery time in Asia/Manila: `ClipIntel/<GroupOrIndependentCreator>/YYYY-MM-DD/Approved/` or `Verify/`. The current foundation does not deliver a working media importer or editor. Internal Approved status will not replace final human viewing or organizer acceptance.

## Verification

Use the existing environment; these commands do not install dependencies. Run sequentially to limit resource contention:

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q --tb=short --ignore=apps/local-worker/tests/test_launcher.py
.\.venv\Scripts\python.exe -B scripts/generate-contract.py --check
npm.cmd run test --workspace apps/web
npm.cmd run typecheck --workspace apps/web
npm.cmd run lint --workspace apps/web
node scripts/test-cloud.mjs
```

Run `npm.cmd run build` before typechecking a fresh checkout to generate Next.js type declarations. Backend tests use isolated synthetic databases under `.local/test-artifacts/`. The excluded launcher test uses standard app ports and must only run after deliberately stopping the user instance. SQL static checks and cloud fixture tests do not establish actual PostgreSQL, deployed Worker or live-provider acceptance.

Optional repeatable browser checks use the existing Chrome installation and separate ports/databases:

```powershell
npm.cmd run test:e2e -- --management-isolated --project=chromium
npm.cmd run test:e2e -- --discovery --project=chromium
```

Do not fetch new browser/tool packages as part of verification. Generated artifacts are retained unless scoped cleanup has been approved; user media and private evidence are not disposable test data.
