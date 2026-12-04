# ClipIntel

Local-first creator, source and clip-discovery management for Windows. Built with a Next.js dashboard, a Python/FastAPI worker and SQLite persistence.

This is a development checkpoint. Creator/source management, manual public links and timestamp selections are implemented. Twitch and YouTube metadata integrations and cloud-sync components have automated fixture coverage; real-provider and cloud acceptance remain pending. The local-media foundation is partial: importing, automatic clipping, transcription, rendering and publishing are not available as a complete workflow. yt-dlp and AutoClip are not integrated.

## Run locally

With the existing locked dependencies installed:

```powershell
npm.cmd run build
powershell -NoProfile -File scripts/start-local.ps1
```

Open <http://127.0.0.1:3000/creators>. Enter the one-time code from the protected local file path printed by the launcher. Keep this code and all credentials private.

```powershell
powershell -NoProfile -File scripts/stop-local.ps1
```

See [usage and verification](docs/USAGE.md) for configuration, persistence, security boundaries and test commands. The tested toolchain is Windows PowerShell, Python 3.12.10, Node 24.21.0 and npm 11.10.0. Dependency versions are pinned in [package-lock.json](package-lock.json) and [requirements-phase1.lock](requirements-phase1.lock); review these before installing on another machine.

## Project layout

- `apps/web`: local dashboard and web tests.
- `apps/local-worker`: authenticated API, SQLite stores, provider adapters and backend tests.
- `apps/cloud-monitor`: undeployed metadata-monitoring components and fixture tests.
- `database`: versioned local/cloud migrations and SQL checks.
- `packages/shared-types`: generated API contracts.
- `scripts`, `tests`, `tools`: local runners, integration fixtures and diagnostics.

Private data, credentials, media, models, generated builds and local development records are excluded from version control. Runtime processing is local; no paid service or automatic posting is enabled.
