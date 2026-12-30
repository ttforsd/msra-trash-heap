## Project Specification: MSRA Notes-to-HTML App

### 1. Overview

A self-hosted, fully containerized web application designed for headless home lab deployment. It turns sparse, growing MSRA revision notes (Markdown) into a cleanly organised, continuously updated HTML reference. A dedicated, hardened **OpenCode** container (backed by **OpenCode Go**) reads the workspace files and applies surgical, diff-guided edits to `rendered.html`—preserving layout and styling as the notes grow, with automatic Git versioning so bad edits can always be rolled back.

---

### 2. Core Design Decisions

* **Headless Home Lab Deployment (Two-Service Docker Compose):** Both the FastAPI web app and OpenCode run in Docker. The `web` UI binds to `0.0.0.0:3000` for access from any device on the home LAN (or via Tailscale/WireGuard), while `opencode` has **no exposed host ports** and is reachable only by `web` over Docker's private internal network (`http://opencode:4096`).
* **OpenCode Go Integration:** Authenticated via `OPENCODE_API_KEY` in `.env` (passed into the `opencode` container via `env_file`), with models configured using the `opencode-go/` prefix in `workspace/opencode.jsonc`.
* **Diff-Guided Prompts:** FastAPI computes a unified diff (`difflib`) between the previous and current `notes.md` and includes it in the prompt, so the agent targets exact changes rather than re-scanning the entire document.
* **Coalescing Update Queue:** Uses a single-slot pending queue with 3-second debounced auto-save. Rapid edits are batched into one follow-up run automatically instead of rejecting concurrent saves.
* **Workspace Git History & Rollback:** `./workspace` is tracked as a local Git repo; every successful render creates a commit, enabling one-click **Undo / Restore** in the UI if the agent breaks the layout.
* **Strict Permission & Iframe Sandboxing:** OpenCode is restricted to file tools only (shell/bash disabled in `opencode.jsonc`), and the preview `<iframe>` uses `sandbox` attributes so rendered HTML cannot execute scripts against the host app.
* **Live Status via SSE:** Server-Sent Events push real-time agent status and trigger automatic preview reloads without polling.

---

### 3. System Architecture & Data Flow

1. **Frontend (`public/index.html`):** Split-screen UI (Markdown editor + sandboxed `<iframe>` preview), listening to `GET /api/events` (SSE) for live status and reload triggers.
2. **Web Container (`web` — FastAPI + Git):** Exposed on `0.0.0.0:3000`. Serves the UI, manages `notes.md`, computes diffs, runs Git snapshots/rollbacks, enforces the coalescing update queue, and calls OpenCode over the internal Docker network (`http://opencode:4096`) via `httpx`.
3. **Agent Container (`opencode` — OpenCode Server):** Runs `opencode serve` on internal port `4096` with no host ports exposed, authenticated with `OPENCODE_API_KEY`, dropped Linux capabilities, resource caps, and access restricted strictly to `/workspace`.
4. **Shared Volume (`./workspace`):** Bind-mounted into both containers (`/app/workspace` in `web`, `/workspace` in `opencode`) as the single source of truth for `notes.md`, `rendered.html`, and `opencode.jsonc`.

---

### 4. Repository Structure

```text
├── .env                    # OPENCODE_API_KEY & OPENCODE_SERVER_PASSWORD (gitignored)
├── .env.example            # Template for required environment variables
├── .gitignore
├── Dockerfile              # Python 3.12-slim + git image for the FastAPI web app
├── docker-compose.yml      # Orchestrates `web` and `opencode` containers
├── requirements.txt        # fastapi, uvicorn, httpx, python-dotenv
├── main.py                 # FastAPI backend + queue + SSE + git snapshots
├── public/
│   └── index.html          # Split-screen editor, history controls, sandboxed preview
└── workspace/              # Shared bind mount (local git repo)
    ├── opencode.jsonc      # OpenCode Go model, reasoning effort, and tool permissions
    ├── notes.md            # Source of truth (user's sparse MSRA notes)
    └── rendered.html       # Agent-maintained HTML output

```

---

### 5. Functional Requirements

#### Frontend

* **Split-screen layout:** Left pane has a Markdown `<textarea>`, status indicator (including OpenCode container health), manual **Update Now** button, **Auto-save** toggle (3s debounce), and **Undo** button. Right pane renders `/rendered.html` inside `<iframe sandbox="allow-same-origin">` (scripts blocked).
* **Real-time updates:** Subscribes to `GET /api/events` (SSE) to display states (`idle`, `queued`, `updating`, `error`) and automatically cache-bust/reload the `<iframe>` when a render completes.

#### Backend (FastAPI)

* **Coalescing Queue:** An `asyncio.Lock` plus a single `pending_update` flag ensures only one OpenCode session runs at a time. If new edits arrive mid-run, `notes.md` is saved immediately and one follow-up run triggers as soon as the active run finishes.
* **Diff-Guided Prompting:** Compares `notes.md` against the last committed version and passes the diff alongside instructions to organise the MSRA notes cleanly into `rendered.html` while preserving existing CSS and structure.
* **Output Validation & Versioning:** After OpenCode finishes, FastAPI verifies `rendered.html` is non-empty valid HTML. If valid, it commits `notes.md` and `rendered.html` in `workspace/`. If invalid or timed out (120s limit), it restores the last known-good `rendered.html` and emits an error event.
* **Container Health Check:** `GET /api/health` pings `http://opencode:4096` so the UI warns immediately if the agent container is unreachable.

---

### 6. API Endpoints (FastAPI)

| Method | Path | Description | Response |
| --- | --- | --- | --- |
| `GET` | `/` | Serves `public/index.html` | `200 OK` (HTML) |
| `GET` | `/api/health` | Checks FastAPI + OpenCode container connectivity | `200 OK` `{"opencode": "up" | "down"}` |
| `GET` | `/api/notes` | Returns current `notes.md` and recent commit history | `200 OK` `{"text": "...", "history": [...]}` |
| `POST` | `/api/update` | Saves `notes.md` and enqueues an OpenCode render | `202 Accepted` `{"status": "updating" | "queued"}` |
| `POST` | `/api/undo` | Reverts `rendered.html` (and optionally `notes.md`) to previous Git commit | `200 OK` `{"ok": true}` |
| `GET` | `/api/events` | SSE stream pushing status changes and reload events | `text/event-stream` |
| `GET` | `/rendered.html` | Serves `workspace/rendered.html` (or placeholder) | `200 OK` (HTML) |

---

### 7. Configuration & Environment

* **`.env` (gitignored):**
* `OPENCODE_API_KEY` — OpenCode Go API key, automatically picked up by the `opencode` container.
* `OPENCODE_SERVER_PASSWORD` — Shared secret used for HTTP Basic Auth between `web` and `opencode`.


* **`workspace/opencode.jsonc`:**
* Sets the default OpenCode Go model (e.g., `"model": "opencode-go/<model-name>"`) and reasoning effort.
* Explicitly disables shell/bash tools so the agent can only read and write files in `/workspace`.



---

### 8. Security & Container Hardening

* **Zero Host Exposure for OpenCode:** The `opencode` service declares no `ports:` mapping—it is only reachable by the `web` container over Docker's internal network.
* **LAN-Only Web UI:** The `web` service binds to `0.0.0.0:3000` (`"3000:3000"`) for headless home lab access. Do not port-forward to the public internet; use Tailscale/WireGuard or a reverse proxy with HTTPS + Basic Auth for remote access.
* **Internal Auth:** `OPENCODE_SERVER_PASSWORD` is enforced via HTTP Basic Auth between `web` and `opencode`.
* **Container Hardening:**
* Both containers run as non-root (`1000:1000`) matching host UID/GID so `./workspace` files remain editable on the host.
* `opencode` runs with `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, and resource limits (`cpus: "1.0"`, `mem_limit: 1g`).


* **XSS Protection:** `<iframe>` uses `sandbox="allow-same-origin"` (no `allow-scripts`), preventing any JavaScript in `rendered.html` from executing or calling FastAPI endpoints.

---

### 9. Deployment & Workflow

1. Copy `.env.example` to `.env` and set `OPENCODE_API_KEY` and `OPENCODE_SERVER_PASSWORD`.
2. Initialize workspace Git tracking once: `git -C workspace init`.
3. Build and start both containers on the home lab: `docker compose up --build -d`.
4. Verify OpenCode Go auth inside the container: `docker compose exec opencode opencode auth list`.
5. Access from any device on your LAN at `http://<homelab-ip>:3000`.
6. *(Optional for active dev)* Uncomment the `./main.py` and `./public` bind mounts in `docker-compose.yml` and pass `--reload` to `uvicorn` for instant hot-reload without rebuilding the image.
7. Stop everything when finished: `docker compose down`.
