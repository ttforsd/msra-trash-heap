# MSRA Notes-to-HTML

Turns sparse MSRA revision notes into an organised, scannable HTML reference page with headings, TOC, tables, emphasis, callouts, and optional audited public-domain images.

## Architecture

- **`web`** (FastAPI, port 3000): editor UI, live Markdown preview, full-screen `/view`, render queue, Git history/undo, SSE status + agent log, theme injection, local image storage.
- **`opencode`** (OpenCode v2, internal port 4096, not published): `build` agent (DeepSeek Flash, variant `high`) renders `notes.md` → `rendered.html`; `image-auditor` subagent independently checks any proposed image.
- Both containers run as uid 1000 and share the host `./workspace` folder:
  - `notes.md` — your notes
  - `rendered.html` — generated page
  - `template.html` — layout/style baseline for consistent renders
  - `opencode.jsonc` — agent model, prompt permissions, auditor config
  - `history/` — timestamped backups of previous notes
  - `assets/` — downloaded images (persistent local files)
  - `.git/` — render history/undo

## Deploy

```bash
cp .env.example .env    # fill in required values
docker compose up --build -d
```

Open <http://localhost:3000/> to edit; rendered-only view at <http://localhost:3000/view>.

GitHub Actions (`.github/workflows/web-image.yml`) builds and pushes the web image to
`ghcr.io/ttforsd/msra-trash-heap/web` on pushes to `main` and `v*.*` tags (`latest`,
`main`, tag name, `sha-<short>`). To deploy the published image instead of building locally:

```bash
docker compose pull web
docker compose up -d --no-build opencode web
```

Set `WEB_IMAGE=ghcr.io/ttforsd/msra-trash-heap/web:<tag>` in `.env` to pin a specific tag.

## Required `.env`

```dotenv
OPENCODE_API_KEY=...
OPENCODE_SERVER_PASSWORD=...
```

Optional: `OPENCODE_SERVER_USERNAME` (default `opencode`), `OPENCODE_IMAGE` (default `ghcr.io/anomalyco/opencode:2.7.0`), `WEB_IMAGE` (default `ghcr.io/ttforsd/msra-trash-heap/web:latest`), `RENDER_TIMEOUT` (default `1800`), `LOG_LEVEL` (default `DEBUG`).
