"""MSRA Notes-to-HTML app — FastAPI backend.

Serves the split-screen editor UI, stores notes.md, asks the OpenCode agent
container to maintain rendered.html, and keeps every successful render in the
workspace's local Git history.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from markdown_it import MarkdownIt
from pydantic import BaseModel

load_dotenv()

LOG_LEVEL = os.environ.get("LOG_LEVEL", "DEBUG").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.DEBUG),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("msra")

BASE_DIR = Path(__file__).resolve().parent
WORKSPACE_DIR = Path(os.environ.get("WORKSPACE_DIR") or (BASE_DIR / "workspace"))
PUBLIC_DIR = BASE_DIR / "public"
NOTES_FILE = WORKSPACE_DIR / "notes.md"
RENDERED_FILE = WORKSPACE_DIR / "rendered.html"
HISTORY_DIR = WORKSPACE_DIR / "history"
ASSETS_DIR = WORKSPACE_DIR / "assets"
OPENCODE_WORKSPACE_DIR = os.environ.get("OPENCODE_WORKSPACE_DIR", "/workspace")

IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGE_MAX_REDIRECTS = 5
_ASSET_NAME_RE = re.compile(r"^[a-f0-9]{16,64}\.(?:jpg|png|gif|webp)$")
_ASSET_MEDIA = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}
_REMOTE_MEDIA_PATTERNS = (
    re.compile(r"<(?:img|source|video|audio|track|embed|iframe)\b[^>]*\b(?:src|srcset|poster)\s*=\s*[\"'][^\"']*(?:https?:)?//", re.I),
    re.compile(r"url\(\s*[\"']?(?:https?:)?//", re.I),
)

OPENCODE_URL = os.environ.get("OPENCODE_URL", "http://opencode:4096").rstrip("/")
OPENCODE_SERVER_PASSWORD = os.environ.get("OPENCODE_SERVER_PASSWORD", "")
OPENCODE_SERVER_USERNAME = os.environ.get("OPENCODE_SERVER_USERNAME", "opencode")
RENDER_TIMEOUT = float(os.environ.get("RENDER_TIMEOUT", "1800"))
HEALTH_TIMEOUT = 2.0
MAX_HISTORY = 20
SSE_KEEPALIVE_SECONDS = 15.0

GIT_USER_NAME = "msra-notes-bot"
GIT_USER_EMAIL = "msra-notes-bot@localhost"

PLACEHOLDER_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MSRA Notes</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
  body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
         max-width: 720px; margin: 64px auto; padding: 0 24px; color: #334155; }
  h1 { color: #0f172a; font-size: 1.4rem; }
</style>
</head>
<body>
  <h1>No rendered notes yet</h1>
  <p>Write notes in the editor and press <strong>Update Now</strong>.</p>
</body>
</html>
"""

# Deterministic theming injected by the server when serving rendered.html.
# The agent never has to produce theme CSS; the same HTML renders in light,
# dark or OLED mode depending on the ?theme= query parameter (or the OS
# preference when no theme is specified).
THEMES = ("light", "dark", "oled")

_THEME_PALETTES = {
    "light": {
        "scheme": "light",
        "bg": "#ffffff",
        "text": "#1e293b",
        "heading": "#0f172a",
        "muted": "#5f6f86",
        "accent": "#2563eb",
        "border": "#e2e8f0",
        "surface": "#f8fafc",
        "code": "#f1f5f9",
        "code_bg": "#f1f5f9",
        "code_fg": "#0f172a",
        "strong": "#0f172a",
        "red": "#dc2626",
        "green": "#15803d",
        "blue": "#2563eb",
        "amber": "#b45309",
        "purple": "#7c3aed",
        "hl_yellow_bg": "#fef08a",
        "hl_yellow_fg": "#713f12",
        "hl_red_bg": "#fee2e2",
        "hl_red_fg": "#991b1b",
        "hl_green_bg": "#dcfce7",
        "hl_green_fg": "#166534",
        "hl_blue_bg": "#dbeafe",
        "hl_blue_fg": "#1e40af",
        "hl_purple_bg": "#ede9fe",
        "hl_purple_fg": "#5b21b6",
    },
    "dark": {
        "scheme": "dark",
        "bg": "#0f172a",
        "text": "#e2e8f0",
        "heading": "#f8fafc",
        "muted": "#94a3b8",
        "accent": "#60a5fa",
        "border": "#334155",
        "surface": "#1e293b",
        "code": "#1e293b",
        "code_bg": "#1e293b",
        "code_fg": "#e2e8f0",
        "strong": "#fb923c",
        "red": "#f87171",
        "green": "#4ade80",
        "blue": "#60a5fa",
        "amber": "#fbbf24",
        "purple": "#c084fc",
        "hl_yellow_bg": "#713f12",
        "hl_yellow_fg": "#fef08a",
        "hl_red_bg": "#7f1d1d",
        "hl_red_fg": "#fecaca",
        "hl_green_bg": "#14532d",
        "hl_green_fg": "#bbf7d0",
        "hl_blue_bg": "#1e3a8a",
        "hl_blue_fg": "#bfdbfe",
        "hl_purple_bg": "#4c1d95",
        "hl_purple_fg": "#ddd6fe",
    },
    "oled": {
        "scheme": "dark",
        "bg": "#000000",
        "text": "#d4d4d8",
        "heading": "#ffffff",
        "muted": "#a1a1aa",
        "accent": "#60a5fa",
        "border": "#27272a",
        "surface": "#0a0a0a",
        "code": "#141414",
        "code_bg": "#141414",
        "code_fg": "#e4e4e7",
        "strong": "#fb923c",
        "red": "#f87171",
        "green": "#4ade80",
        "blue": "#60a5fa",
        "amber": "#fbbf24",
        "purple": "#c084fc",
        "hl_yellow_bg": "#713f12",
        "hl_yellow_fg": "#fef08a",
        "hl_red_bg": "#7f1d1d",
        "hl_red_fg": "#fecaca",
        "hl_green_bg": "#14532d",
        "hl_green_fg": "#bbf7d0",
        "hl_blue_bg": "#1e3a8a",
        "hl_blue_fg": "#bfdbfe",
        "hl_purple_bg": "#4c1d95",
        "hl_purple_fg": "#ddd6fe",
    },
}

_THEME_ELEMENT_RULES = """
html { background: var(--msra-bg) !important; }
body { background: var(--msra-bg) !important; color: var(--msra-text) !important; }
h1, h2, h3, h4, h5, h6 { color: var(--msra-heading) !important; }
a { color: var(--msra-accent) !important; --msra-strong: var(--msra-accent); }
strong, b { color: var(--msra-strong) !important; font-weight: 700; }
hr { border-color: var(--msra-border) !important; }
table, th, td { border-color: var(--msra-border) !important; }
th, td { color: var(--msra-text) !important; }
th { background: var(--msra-surface) !important; color: var(--msra-heading) !important; }
code, pre { background: var(--msra-code-bg) !important; color: var(--msra-code-fg) !important; border-color: var(--msra-border) !important; }
pre code { background: transparent !important; }
blockquote { color: var(--msra-muted) !important; border-left-color: var(--msra-accent) !important; }
mark, .hl, .hl-yellow, .hl-red, .hl-green, .hl-blue, .hl-purple { padding: 0 .18em; border-radius: 3px; }
mark, .hl, .hl-yellow { background: var(--msra-hl-yellow-bg) !important; color: var(--msra-hl-yellow-fg) !important; --msra-strong: var(--msra-hl-yellow-fg); }
.hl-red { background: var(--msra-hl-red-bg) !important; color: var(--msra-hl-red-fg) !important; --msra-strong: var(--msra-hl-red-fg); }
.hl-green { background: var(--msra-hl-green-bg) !important; color: var(--msra-hl-green-fg) !important; --msra-strong: var(--msra-hl-green-fg); }
.hl-blue { background: var(--msra-hl-blue-bg) !important; color: var(--msra-hl-blue-fg) !important; --msra-strong: var(--msra-hl-blue-fg); }
.hl-purple { background: var(--msra-hl-purple-bg) !important; color: var(--msra-hl-purple-fg) !important; --msra-strong: var(--msra-hl-purple-fg); }
.t-red { color: var(--msra-red) !important; --msra-strong: var(--msra-red); }
.t-green { color: var(--msra-green) !important; --msra-strong: var(--msra-green); }
.t-blue { color: var(--msra-blue) !important; --msra-strong: var(--msra-blue); }
.t-amber { color: var(--msra-amber) !important; --msra-strong: var(--msra-amber); }
.t-purple { color: var(--msra-purple) !important; --msra-strong: var(--msra-purple); }
.t-muted { color: var(--msra-muted) !important; --msra-strong: var(--msra-muted); }
.callout { background: var(--msra-surface) !important; color: var(--msra-text) !important; border-left: 3px solid var(--msra-accent); border-radius: 0 6px 6px 0; padding: .6rem .9rem; margin: .75rem 0; }
.callout-warning { border-left-color: var(--msra-amber); }
.callout-danger { border-left-color: var(--msra-red); }
.callout-success { border-left-color: var(--msra-green); }
"""


def _theme_vars(palette: dict[str, str]) -> str:
    parts = []
    for key, value in palette.items():
        if key == "scheme":
            parts.append(f"color-scheme: {value};")
        else:
            parts.append(f"--msra-{key.replace('_', '-')}: {value};")
    return " ".join(parts)


_MD_PREVIEW_RULES = """
.md-preview { background: var(--msra-bg); color: var(--msra-text); font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; font-size: 15px; line-height: 1.55; padding: 20px 24px 40px; }
.md-preview > :first-child { margin-top: 0; }
.md-preview h1, .md-preview h2, .md-preview h3, .md-preview h4, .md-preview h5, .md-preview h6 { color: var(--msra-heading); line-height: 1.25; margin: 1.35em 0 .5em; }
.md-preview h1 { font-size: 1.6rem; }
.md-preview h2 { font-size: 1.25rem; border-bottom: 1px solid var(--msra-border); padding-bottom: .25rem; }
.md-preview h3 { font-size: 1.08rem; }
.md-preview p { margin: .5rem 0 .9rem; }
.md-preview a { color: var(--msra-accent); }
.md-preview strong, .md-preview b { color: var(--msra-strong); font-weight: 700; }
.md-preview ul, .md-preview ol { margin: .4rem 0 .9rem; padding-left: 1.4rem; }
.md-preview li { margin: .2rem 0; }
.md-preview li > ul, .md-preview li > ol { margin: .15rem 0; }
.md-preview table { border-collapse: collapse; width: 100%; margin: .8rem 0 1.1rem; font-size: .92rem; }
.md-preview th, .md-preview td { border: 1px solid var(--msra-border); padding: .4rem .55rem; text-align: left; vertical-align: top; }
.md-preview th { background: var(--msra-surface); color: var(--msra-heading); font-weight: 700; }
.md-preview tr:nth-child(even) td { background: color-mix(in srgb, var(--msra-text) 3%, transparent); }
.md-preview code { background: var(--msra-code-bg); color: var(--msra-code-fg); border-radius: 4px; padding: .1em .3em; font-size: .9em; }
.md-preview pre { background: var(--msra-code-bg); color: var(--msra-code-fg); border: 1px solid var(--msra-border); border-radius: 8px; padding: .75rem 1rem; overflow-x: auto; }
.md-preview pre code { background: transparent; padding: 0; }
.md-preview blockquote { margin: .7rem 0; padding: .25rem 1rem; border-left: 3px solid var(--msra-accent); color: var(--msra-muted); }
.md-preview hr { border: 0; border-top: 1px solid var(--msra-border); margin: 1.4rem 0; }
.md-preview mark { background: var(--msra-hl-yellow-bg); color: var(--msra-hl-yellow-fg); padding: 0 .18em; border-radius: 3px; }
.md-preview img { max-width: 100%; height: auto; }
"""


def _md_preview_css() -> str:
    blocks = []
    for name in ("light", "dark", "oled"):
        blocks.append(f'.md-preview[data-theme="{name}"] {{ {_theme_vars(_THEME_PALETTES[name])} }}')
    blocks.append(_MD_PREVIEW_RULES.strip())
    return "\n".join(blocks) + "\n"


def _theme_style(theme: str | None) -> str:
    if theme in _THEME_PALETTES:
        root = f":root {{ {_theme_vars(_THEME_PALETTES[theme])} }}"
    else:
        light = f":root {{ {_theme_vars(_THEME_PALETTES['light'])} }}"
        dark = (
            "@media (prefers-color-scheme: dark) {"
            f" :root {{ {_theme_vars(_THEME_PALETTES['dark'])} }} }}"
        )
        root = light + "\n" + dark
    return f'<style id="msra-theme">{root}{_THEME_ELEMENT_RULES}</style>'


_FAVICON_LINK = '<link rel="icon" type="image/svg+xml" href="/favicon.svg">'

_EXTERNAL_HREF_RE = re.compile(r"^(?:https?:)?//", re.IGNORECASE)
_HREF_ATTR_RE = re.compile(r"""href\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""", re.IGNORECASE)


def _externalize_links(html: str) -> str:
    """Make external http(s) links open in a new tab; leave #anchors alone."""

    def rewrite(match: re.Match[str]) -> str:
        attrs = match.group(1)
        href_match = _HREF_ATTR_RE.search(attrs)
        if not href_match:
            return match.group(0)
        href = next((g for g in href_match.groups() if g is not None), "")
        if not _EXTERNAL_HREF_RE.match(href.strip()):
            return match.group(0)
        cleaned = re.sub(
            r"""\s+target\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+)""", "", attrs, flags=re.IGNORECASE
        )
        cleaned = re.sub(
            r"""\s+rel\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+)""", "", cleaned, flags=re.IGNORECASE
        ).rstrip()
        return f'<a{cleaned} target="_blank" rel="noopener noreferrer">'

    return re.sub(r"<a\b([^>]*)>", rewrite, html, flags=re.IGNORECASE)


def _detect_image_type(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ("png", "image/png")
    if data.startswith(b"\xff\xd8\xff"):
        return ("jpg", "image/jpeg")
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ("gif", "image/gif")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("webp", "image/webp")
    return None


def apply_theme(html: str, theme: str | None = None) -> str:
    """Inject the deterministic theme stylesheet into a rendered HTML document."""
    if theme is not None:
        theme = theme.lower()
    injection = _FAVICON_LINK + _theme_style(theme)
    match = re.search(r"</head\s*>", html, re.IGNORECASE)
    if match:
        return html[:match.start()] + injection + html[match.start():]
    match = re.search(r"<body\b[^>]*>", html, re.IGNORECASE)
    if match:
        return html[:match.end()] + injection + html[match.end():]
    match = re.search(r"<html\b[^>]*>", html, re.IGNORECASE)
    if match:
        return html[:match.end()] + injection + html[match.end():]
    return injection + html


class RenderError(RuntimeError):
    """A render produced unusable output (or the agent failed)."""


class UpdateRequest(BaseModel):
    text: str


class MarkdownRequest(BaseModel):
    text: str


MARKDOWN = (
    MarkdownIt("commonmark", {"html": False, "breaks": True})
    .enable("table")
    .enable("strikethrough")
)


class UndoRequest(BaseModel):
    include_notes: bool = False


class AppState:
    def __init__(self) -> None:
        self.status = "idle"
        self.detail = ""
        self.pending = False
        self.worker_running = False
        self.worker_task: asyncio.Task[None] | None = None
        self.lock = asyncio.Lock()  # guards pending / worker_running / worker_task
        self.save_lock = asyncio.Lock()  # serializes notes writes + backups
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.agent_log: list[str] = []


state = AppState()


# --------------------------------------------------------------------------
# SSE helpers
# --------------------------------------------------------------------------

def publish(event: dict[str, Any]) -> None:
    for queue in list(state.subscribers):
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            # Slow client: drop the event rather than blocking the worker.
            pass


def set_status(status: str, detail: str = "") -> None:
    state.status = status
    state.detail = detail
    publish({"type": "status", "status": status, "detail": detail})


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event)}\n\n"


AGENT_LOG_LIMIT = 200


def add_agent_log(message: str) -> None:
    line = f"{datetime.now(timezone.utc).strftime('%H:%M:%SZ')} {message}"
    state.agent_log.append(line)
    if len(state.agent_log) > AGENT_LOG_LIMIT:
        del state.agent_log[:-AGENT_LOG_LIMIT]
    publish({"type": "agent_log", "line": line})
    logger.debug("Agent log: %s", message)


def reset_agent_log() -> None:
    state.agent_log.clear()
    publish({"type": "agent_log_reset"})


# --------------------------------------------------------------------------
# Workspace files
# --------------------------------------------------------------------------

def read_notes() -> str:
    if not NOTES_FILE.exists():
        return ""
    return NOTES_FILE.read_text(encoding="utf-8")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


async def save_notes(text: str) -> bool:
    """Save notes.md, archiving the previous copy with a UTC timestamp.

    Only called for web-UI-initiated changes. Returns True when the content
    actually changed (and a backup was therefore written).
    """
    async with state.save_lock:
        current = read_notes() if NOTES_FILE.exists() else None
        if current == text:
            logger.debug("save_notes: content unchanged, nothing to do")
            return False

        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        if current is not None:
            HISTORY_DIR.mkdir(parents=True, exist_ok=True)
            stamp = _utc_stamp()
            dest = HISTORY_DIR / f"notes-{stamp}.md"
            suffix = 1
            while dest.exists():
                dest = HISTORY_DIR / f"notes-{stamp}-{suffix}.md"
                suffix += 1
            dest.write_text(current, encoding="utf-8")
            logger.info("Archived previous notes.md to history/%s", dest.name)

        NOTES_FILE.write_text(text, encoding="utf-8")
        logger.info("Saved notes.md (%d chars)", len(text))
        return True


def ensure_workspace() -> None:
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    if not NOTES_FILE.exists():
        NOTES_FILE.write_text("", encoding="utf-8")
    if not (WORKSPACE_DIR / ".git").exists():
        logger.info("Initializing git repository in %s", WORKSPACE_DIR)
        _git("init", "-q")


# --------------------------------------------------------------------------
# Git helpers
# --------------------------------------------------------------------------

def _git(
    *args: str,
    check: bool = False,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    cmd = ["git", "-c", f"safe.directory={WORKSPACE_DIR}", "-C", str(WORKSPACE_DIR), *args]
    return subprocess.run(cmd, capture_output=True, text=text, check=check)


def git_show(rev: str, path: str) -> str | None:
    """Return a file's content at <rev>:<path>, or None if unavailable."""
    res = _git("show", f"{rev}:{path}")
    if res.returncode != 0:
        return None
    return res.stdout


def git_history(limit: int = MAX_HISTORY) -> list[dict[str, str]]:
    res = _git("log", f"-n{limit}", "--format=%H%x1f%s%x1f%cI")
    if res.returncode != 0:
        return []
    entries: list[dict[str, str]] = []
    for line in res.stdout.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 3:
            entries.append({"hash": parts[0], "message": parts[1], "timestamp": parts[2]})
    return entries


def _has_staged_changes() -> bool:
    return _git("diff", "--cached", "--quiet").returncode != 0


def _git_commit_staged(message: str) -> bool:
    if not _has_staged_changes():
        return False
    _git(
        "-c", f"user.name={GIT_USER_NAME}",
        "-c", f"user.email={GIT_USER_EMAIL}",
        "commit", "-q", "-m", message,
        check=True,
    )
    return True


def commit_render(run_notes: str, message: str) -> bool:
    """Commit the exact notes that the render was based on, plus rendered.html.

    notes.md may have been edited again while the agent was running; in that
    case commit the run's version and leave the newer on-disk text uncommitted,
    so the follow-up render computes a non-empty diff against it.
    """
    disk_notes = read_notes()
    try:
        if disk_notes != run_notes:
            NOTES_FILE.write_text(run_notes, encoding="utf-8")
        _git("add", "--", "notes.md", "rendered.html")
        return _git_commit_staged(message)
    finally:
        if disk_notes != run_notes:
            NOTES_FILE.write_text(disk_notes, encoding="utf-8")


# --------------------------------------------------------------------------
# OpenCode client + render pipeline
# --------------------------------------------------------------------------

def _opencode_auth() -> httpx.BasicAuth | None:
    if not OPENCODE_SERVER_PASSWORD:
        return None
    return httpx.BasicAuth(OPENCODE_SERVER_USERNAME, OPENCODE_SERVER_PASSWORD)


def _open_code_error_detail(messages: Any) -> str | None:
    """Extract the most recent error message from an OpenCode message list."""
    if not isinstance(messages, list):
        return None
    for item in reversed(messages):
        if not isinstance(item, dict):
            continue
        error = item.get("error")
        if isinstance(error, dict):
            detail = error.get("message") or error.get("type")
            if detail:
                return str(detail)
        elif error:
            return str(error)
    return None


def _error_text(error: Any) -> str:
    if isinstance(error, dict):
        text = error.get("message") or error.get("type") or error
    elif error is None:
        text = "unknown error"
    else:
        text = error
    return str(text)[:240]


def _tool_target(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in ("filePath", "file_path", "path", "pattern", "command", "query", "url"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().replace("\n", " ")[:120]
    return ""


def _format_agent_event(event: dict[str, Any], tool_names: dict[str, str]) -> str | None:
    """Turn an OpenCode v2 event into a short human-readable log line."""
    etype = str(event.get("type") or "")
    data = event.get("data") if isinstance(event.get("data"), dict) else {}

    if etype == "session.execution.started":
        return "Agent execution started"
    if etype == "session.execution.succeeded":
        return "Agent execution succeeded"
    if etype == "session.execution.interrupted":
        return "Agent execution interrupted"
    if etype == "session.execution.failed":
        return f"Agent execution failed: {_error_text(data.get('error'))}"
    if etype == "session.step.started":
        model = data.get("model") if isinstance(data.get("model"), dict) else {}
        name = "/".join(
            str(part) for part in (model.get("providerID"), model.get("id") or model.get("modelID")) if part
        )
        variant = model.get("variant")
        if variant:
            name += f"#{variant}"
        return f"Step started ({name or 'model'})"
    if etype == "session.step.first-token":
        return "First token received"
    if etype == "session.step.ended":
        return f"Step ended ({data.get('finish') or 'done'})"
    if etype == "session.step.failed":
        return f"Step failed: {_error_text(data.get('error'))}"
    if etype == "session.reasoning.started":
        return "Reasoning started"
    if etype == "session.reasoning.ended":
        return "Reasoning finished"
    if etype == "session.text.started":
        return "Writing response"
    if etype == "session.text.ended":
        text = data.get("text")
        return f"Response ready ({len(text)} chars)" if isinstance(text, str) else "Response ready"
    if etype == "session.tool.input.started":
        name = str(data.get("name") or "tool")
        if data.get("id") is not None:
            tool_names[str(data.get("id"))] = name
        return f"Preparing tool: {name}"
    if etype == "session.tool.called":
        name = tool_names.get(str(data.get("id"))) or str(data.get("tool") or "tool")
        target = _tool_target(data.get("input"))
        return f"Calling tool: {name}{(' ' + target) if target else ''}"
    if etype == "session.tool.success":
        return f"Tool succeeded: {tool_names.get(str(data.get('id')), 'tool')}"
    if etype == "session.tool.failed":
        name = tool_names.get(str(data.get("id")), "tool")
        return f"Tool failed: {name}: {_error_text(data.get('error'))}"
    if etype == "session.retry.scheduled":
        return "Retry scheduled"
    if etype == "session.compaction.started":
        return "Context compaction started"
    if etype == "session.compaction.ended":
        return "Context compaction finished"
    if etype == "session.compaction.failed":
        return f"Context compaction failed: {_error_text(data.get('error'))}"
    if etype == "permission.asked":
        return f"Permission requested: {data.get('permission') or data.get('action') or 'tool'}"
    return None


async def _stream_opencode_events(session_id: str) -> None:
    """Forward live OpenCode events for one session into the UI agent log."""
    timeout = httpx.Timeout(10.0, read=None)
    tool_names: dict[str, str] = {}
    while True:
        try:
            async with httpx.AsyncClient(base_url=OPENCODE_URL, auth=_opencode_auth(), timeout=timeout) as client:
                async with client.stream("GET", "/api/event") as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        try:
                            event = json.loads(line[6:])
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(event, dict):
                            continue
                        data = event.get("data") if isinstance(event.get("data"), dict) else {}
                        if data.get("sessionID") != session_id:
                            continue
                        message = _format_agent_event(event, tool_names)
                        if message:
                            add_agent_log(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("OpenCode event stream error: %s", exc)
        await asyncio.sleep(1.0)


async def run_opencode(prompt: str) -> None:
    """Send the render prompt to the OpenCode v2 server and wait for completion.

    All OpenCode-server-specific HTTP details live here.
    """
    timeout = httpx.Timeout(RENDER_TIMEOUT, connect=10.0)
    async with httpx.AsyncClient(base_url=OPENCODE_URL, auth=_opencode_auth(), timeout=timeout) as client:
        logger.debug("OpenCode: creating session at %s", OPENCODE_URL)
        created = await client.post("/api/session", json={"title": "msra-notes-render"})
        created.raise_for_status()
        session_id = ((created.json() or {}).get("data") or {}).get("id")
        if not session_id:
            raise RenderError("OpenCode did not return a session id")
        logger.debug("OpenCode: session %s created; sending prompt (%d chars)", session_id, len(prompt))
        add_agent_log(f"OpenCode session created; sending prompt ({len(prompt)} chars)")

        stream_task = asyncio.create_task(_stream_opencode_events(session_id))
        try:
            prompted = await client.post(
                f"/api/session/{session_id}/prompt",
                json={"text": prompt},
            )
            prompted.raise_for_status()
            logger.debug("OpenCode: prompt queued in session %s; waiting for agent to stop", session_id)
            add_agent_log("Prompt queued; waiting for agent")

            waited = await client.post(f"/api/experimental/session/{session_id}/wait")
            waited.raise_for_status()

            session_resp = await client.get(f"/api/session/{session_id}")
            session_resp.raise_for_status()
            session_data = (session_resp.json() or {}).get("data") or {}
            outcome = session_data.get("outcome")
            logger.debug("OpenCode: session %s finished with outcome=%s", session_id, outcome)
            add_agent_log(f"OpenCode session ended: {outcome or 'unknown'}")
            if outcome == "succeeded":
                return

            detail = None
            try:
                messages_resp = await client.get(
                    f"/api/session/{session_id}/message",
                    params={"order": "asc"},
                )
                if messages_resp.status_code == 200:
                    detail = _open_code_error_detail((messages_resp.json() or {}).get("data"))
            except Exception:
                pass

            if outcome == "interrupted":
                raise RenderError("OpenCode session was interrupted")
            raise RenderError(f"OpenCode reported an error: {detail or outcome or 'unknown error'}")
        finally:
            stream_task.cancel()

            def _consume_task_result(task: asyncio.Task[Any]) -> None:
                try:
                    task.exception()
                except (asyncio.CancelledError, Exception):
                    pass

            stream_task.add_done_callback(_consume_task_result)
            try:
                logger.debug("OpenCode: deleting session %s", session_id)
                await client.delete(f"/api/session/{session_id}")
            except Exception as exc:
                logger.debug("OpenCode: session %s cleanup failed: %s", session_id, exc)


def build_prompt(run_notes: str, diff: str) -> str:
    if diff.strip():
        diff_block = f"```diff\n{diff}\n```"
    else:
        diff_block = "(notes.md is unchanged since the last rendered version)"

    return f"""You are maintaining a standalone HTML reference page rendered from Markdown revision notes.

Files in your workspace:
- notes.md — the source of truth (the user's sparse MSRA revision notes, which may be in random or fragmented order)
- template.html — READ-ONLY canonical page template: layout, CSS, TOC sidebar, section markup and theme-aware class conventions
- rendered.html — the HTML reference page that you maintain
- assets/ — downloaded public-domain images (served at /assets/…)

Goal:
Turn the notes into a scannable, well-structured revision reference. Start from template.html and keep its skeleton, layout CSS, TOC sidebar and theme-aware conventions as the stable baseline so every render is structurally consistent and flicker-free; do NOT redesign from scratch. You still have full freedom to organise, regroup and reorder the content (sections, bullets, tables, highlights, callouts, images) for clarity and coherence, and to add minimal page-specific CSS using the theme variables only when genuinely needed. The one hard rule is completeness: every fact, drug, value, link and nuance in notes.md must be preserved — never drop, invent or alter information.

Content & style:
- Template consistency: base rendered.html on template.html — reuse its document structure, `<style>` block, `.layout` / `.toc` / `.content` / `.section` / `.page-header` / `.legend` markup, heading ids and TOC structure. Replace all placeholder text and remove unused placeholder blocks (keep the colour key). Keep its CSS rules unchanged unless an addition is clearly necessary (append page-specific tweaks using --msra-* variables). Never modify template.html.
- Colour key: include the colour legend from template.html once directly below the page header and before the first content section, with all six text-colour meanings and all five highlight meanings matching the semantics above. Do not add it to the TOC, and do not drop any colour from the key.
- Tone & presentation: professional, information-dense and efficient — a clean revision reference. No fluff: avoid filler intros, motivational or chatty copy, verbose prose, redundant summaries, repetition, or decorative clutter. Every element should earn its place; use concise labels and restrained, consistent styling (type scale, spacing, borders) so information is easy to scan and absorb quickly.
- Group related facts under clear, meaningful section headings; add subheadings where they help. Order sections in a logical study flow.
- Make the page scannable: prefer short bullets over long sentences or paragraphs. Break dense facts into nested bullet points if required.
- Abbreviations: avoid undefined abbreviations and acronyms. Very well-known ones in a medical context (e.g. ECG) may be used directly without expansion. Non-obvious ones (e.g. TENS, SJS) must be spelled out on first use — e.g. "transcutaneous electrical nerve stimulation (TENS)", "Stevens-Johnson syndrome (SJS)" — then used consistently. If notes only give an abbreviation and its expansion is uncertain, keep it as written rather than guessing.
- Use tables for comparisons and multi-attribute lists (e.g. drug → side effect), and keep every link from the notes.
- Reference links: render them as ordinary external <a href="https://..."> links — the app automatically makes them open in a new tab outside the preview. Never embed reference pages or external content in <iframe> elements. In-page TOC links stay as href="#section-id" so they jump within the page.
- Layout preference (important): arrange concepts in a single vertical column, stacked one after another. Do not put concepts side by side — no two-column/multi-column grids, side-by-side cards or bubbles, two-column lists, or horizontal rows of concept boxes. Cards/callouts should be full-width and stacked vertically. Tables are the one allowed exception (and are encouraged for comparisons).
- The table of contents must mirror the page hierarchy as a vertical stacked list of links (one item per line), never a multi-column grid or horizontal wrap. Include nested entries for subheaders as well: top-level entries for main sections (h2), with nested, indented sub-entries for their subheader/subtopic headings (h3, and h4 if used) using nested <ul>/<li> lists or equivalent indentation; every entry links to that heading's id. On desktop/wide screens (roughly ≥ 960px), place the TOC in a left sidebar beside the main content and make it follow while scrolling (e.g. position: sticky; top: 1rem; align-self: start; max-height: calc(100vh - 2rem); overflow-y: auto), with all content in a single column to its right. On narrow screens, stack the TOC above the content. The sidebar TOC + content split is the only allowed side-by-side layout; concept cards/bubbles must still be stacked vertically. Give every section and subheader an id so the TOC anchor links jump to them.
- The input may be in a random order — reorder and regroup freely to achieve logical and structural coherence.
- You have full stylistic freedom to draw focus to important bits while keeping the page clean and professional (no decorative excess): use <strong> (bold), <em> (italic), <mark> or highlighted spans, coloured text, inline code, badges, cards, spacing and callouts wherever they help a fact stand out. Use emphasis deliberately and generously — not just once or twice — so key facts are visually scannable throughout every major section: colour important keywords, labels, values, warnings and statuses consistently (but never colour whole paragraphs). Define a consistent colour semantics and apply it across the page: red class="t-red" for contraindications, danger signs, do-not-give, severe/abnormal findings; green class="t-green" for safe, preferred, first-line, normal findings; blue class="t-blue" for definitions, mechanisms and key concepts; amber class="t-amber" for cautions, monitoring, dose adjustments and warnings; purple class="t-purple" for rare conditions, clinical pearls or classifications; muted class="t-muted" for secondary context and caveats. Combine coloured text with <strong> for high-yield terms. Highlight short phrases (2–6 words, never whole sentences) with the same colour logic: class="hl-yellow" (or "hl" / <mark>) for high-yield must-remember key points, "hl-red" for critical warnings/contraindications/dangerous findings, "hl-green" for safe/preferred/normal findings, "hl-blue" for key definitions/mechanisms, "hl-purple" for rare conditions/clinical pearls/exceptions. The app injects light/dark/OLED theme CSS and provides these ready-made theme-aware classes (do not hard-code hex colours):
  - Highlights: class="hl" or "hl-yellow", "hl-red", "hl-green", "hl-blue", "hl-purple" on a <span>, e.g. <span class="hl-red">do not give</span>, <span class="hl-yellow">must remember</span>
  - Text colours: class="t-red", "t-green", "t-blue", "t-amber", "t-purple", "t-muted" on a <span>, e.g. <span class="t-red">contraindicated</span>, <span class="t-green">first-line</span>, <span class="t-amber">monitor</span>
  - Callout boxes: <div class="callout">…</div>, optionally with "callout-warning", "callout-danger" or "callout-success"
  - Layout CSS may freely use the theme variables: backgrounds --msra-bg, --msra-surface, --msra-code-bg; text --msra-text, --msra-heading, --msra-muted, --msra-code-fg; accents --msra-accent, --msra-red, --msra-green, --msra-blue, --msra-amber, --msra-purple; borders --msra-border. (Use background variables only for backgrounds and text variables only for text.)
- Keep clean semantic HTML and layout CSS (spacing, typography, max-width, bullet/table styling). Use the theme-aware classes/variables above for all colours so the page works in light, dark and OLED themes. Do not add <script> tags or executable JavaScript.

Images (optional — use your judgement, only when an image clearly improves clarity, delivery or understanding):
- You may add a few high-value images (e.g. classic clinical sign, rash, ECG pattern, anatomy diagram) when they genuinely help understanding. Prefer no image over a decorative or marginal one.
- Images MUST be public domain (PD / CC0). Prefer Wikimedia Commons or other authoritative sources with clearly documented PD/CC0 status. NEVER use generated/AI images (do not call generate_image), stock images, or copyrighted/CC-BY/CC-BY-SA/NC/ND images. Confirm public-domain status from the source page/metadata (e.g. Wikimedia Commons API extmetadata) before using; if the license cannot be verified, do not use the image.
- To bring an image into the workspace, use webfetch on: http://web:3000/api/assets/fetch?url=<url-encoded https image URL> — it downloads the raster image (png/jpg/gif/webp, ≤10 MiB) from any public internet host (private/internal addresses and non-https URLs are blocked) and stores it persistently as a local file under workspace assets/ (content-addressed, shared with the host). It returns JSON with "path" (e.g. "/assets/<hash>.jpg") and "file" (e.g. "/workspace/assets/<hash>.jpg"). Remote-hotlinked media is rejected by validation, so reference only the returned local path: <figure><img src="/assets/<hash>.jpg" alt="specific description"><figcaption>concise caption — <a href="source page">Source name</a> (public domain)</figcaption></figure>. Never hotlink external image URLs in src.
- Keep images in the vertical flow: full-width/block (max-width:100%, height:auto), rounded corners, theme-aware caption using var(--msra-muted); no side-by-side image galleries.
- Mandatory audit: before finishing, call the image-auditor subagent (subagent tool) with a complete request for EVERY image you add: local file path (/workspace/assets/...), source page URL, license metadata/evidence, exact insertion site (section heading + surrounding fact), caption/alt text, and why the image helps. Wait for its report. Keep only images with VERDICT: APPROVE; remove or fix and re-audit any rejected image. If none pass, leave the page without images.

Workflow:
1. Read notes.md, template.html and rendered.html (if it exists).
2. Apply the diff below (what changed since the last render), but refactor existing sections freely when it makes the whole page more coherent, scannable and logically structured — always preserving the template's structure, layout CSS and theme conventions. Even if notes.md is unchanged, if the current rendered.html underuses coloured text/highlights/callouts, enrich the emphasis now using the colour semantics above.
3. If you add any image, complete the mandatory image-auditor check above before writing the final file.
4. If rendered.html is missing, empty or invalid, create it from template.html as a clean, self-contained HTML document.
5. Only modify rendered.html. Never modify notes.md or template.html, and do not create other files.
6. Write the complete updated HTML to rendered.html using your file tools.

Diff of notes.md since the last rendered version:
{diff_block}

Notes snapshot used for this render (in case the file changes while you work):
```markdown
{run_notes}
```
"""


def build_diff(previous: str, current: str) -> str:
    lines = difflib.unified_diff(
        previous.splitlines(keepends=True),
        current.splitlines(keepends=True),
        fromfile="notes.md (last rendered)",
        tofile="notes.md (current)",
    )
    return "".join(lines)


def validate_rendered(html: str) -> str | None:
    if not html.strip():
        return "rendered.html is empty"
    lowered = html.lower()
    if "<html" not in lowered or "</html>" not in lowered:
        return "rendered.html does not look like a complete HTML document"
    if any(pattern.search(html) for pattern in _REMOTE_MEDIA_PATTERNS):
        return "rendered.html references remote media; download images locally via /api/assets/fetch and use /assets/... paths"
    return None


def _restore_rendered(backup: bytes | None) -> None:
    try:
        if backup is None:
            if RENDERED_FILE.exists():
                RENDERED_FILE.unlink()
        else:
            RENDERED_FILE.write_bytes(backup)
    except OSError:
        pass


async def _render_once() -> None:
    run_notes = read_notes()
    previous_notes = git_show("HEAD", "notes.md") or ""
    diff = build_diff(previous_notes, run_notes)
    backup = RENDERED_FILE.read_bytes() if RENDERED_FILE.exists() else None
    logger.debug("Render start: notes=%d chars, diff=%d chars", len(run_notes), len(diff))
    reset_agent_log()
    add_agent_log(f"Render started (notes {len(run_notes)} chars, diff {len(diff)} chars)")

    try:
        prompt = build_prompt(run_notes, diff)
        logger.debug("Sending render prompt (%d chars) to OpenCode", len(prompt))
        try:
            await run_opencode(prompt)
        except httpx.TimeoutException as exc:
            raise RenderError(f"OpenCode timed out after {int(RENDER_TIMEOUT)}s") from exc

        html = RENDERED_FILE.read_text(encoding="utf-8") if RENDERED_FILE.exists() else ""
        problem = validate_rendered(html)
        if problem:
            raise RenderError(problem)
        logger.debug("rendered.html validated (%d chars)", len(html))
        add_agent_log(f"Validated rendered.html ({len(html)} chars)")

        committed = commit_render(run_notes, f"Render notes ({_utc_iso()})")
        logger.info("Render succeeded; committed=%s", committed)
        add_agent_log("Committed render" if committed else "No changes to commit")
    except Exception:
        logger.debug("Render failed; restoring previous rendered.html")
        add_agent_log("Render failed; restoring previous rendered.html")
        _restore_rendered(backup)
        raise


def _error_message(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"OpenCode returned HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        return f"Could not reach OpenCode: {exc.__class__.__name__}"
    message = str(exc).strip()
    return message or exc.__class__.__name__


# --------------------------------------------------------------------------
# Coalescing update queue
# --------------------------------------------------------------------------

async def enqueue_update() -> str:
    queued = False
    async with state.lock:
        if state.worker_running:
            state.pending = True
            queued = True
        else:
            state.worker_running = True
            state.pending = False
            state.worker_task = asyncio.create_task(_worker())

    if queued:
        logger.debug("Update queued behind active render")
        set_status("queued")
        return "queued"
    logger.debug("Update accepted; starting render worker")
    return "updating"


async def _worker() -> None:
    try:
        while True:
            logger.info("Worker: starting render")
            set_status("updating")
            try:
                await _render_once()
            except Exception as exc:
                message = _error_message(exc)
                logger.error("Worker: render failed: %s", message)
                add_agent_log(f"Render failed: {message}")
                publish({"type": "error", "message": message})
                set_status("error", message)
            else:
                logger.info("Worker: render complete")
                add_agent_log("Render complete")
                set_status("idle")
                publish({"type": "reload"})

            async with state.lock:
                if state.pending:
                    state.pending = False
                    continue
                state.worker_running = False
                state.worker_task = None
                break
    except BaseException:
        async with state.lock:
            state.worker_running = False
            state.worker_task = None
        raise


# --------------------------------------------------------------------------
# Undo
# --------------------------------------------------------------------------

def perform_undo(include_notes: bool) -> None:
    parent = _git("rev-parse", "--verify", "HEAD~1")
    if parent.returncode != 0:
        raise HTTPException(status_code=400, detail="No previous snapshot to restore")
    if _git("show", "HEAD~1:rendered.html").returncode != 0:
        raise HTTPException(status_code=400, detail="Previous snapshot does not contain rendered.html")

    # Drop the latest render commit and restore the files from its parent,
    # keeping unrelated uncommitted notes edits unless include_notes is set.
    _git("reset", "--mixed", "HEAD~1", check=True)
    paths = ["rendered.html", "notes.md"] if include_notes else ["rendered.html"]
    res = _git("checkout", "HEAD", "--", *paths)
    if res.returncode != 0:
        raise HTTPException(status_code=400, detail="Could not restore files from the previous snapshot")
    logger.info("Undo: restored %s from previous commit", ", ".join(paths))


# --------------------------------------------------------------------------
# FastAPI app
# --------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    logger.info(
        "Starting MSRA Notes: workspace=%s opencode=%s log_level=%s render_timeout=%ss",
        WORKSPACE_DIR, OPENCODE_URL, LOG_LEVEL, int(RENDER_TIMEOUT),
    )
    ensure_workspace()
    yield
    logger.info("Shutting down MSRA Notes")


app = FastAPI(title="MSRA Notes", lifespan=lifespan)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(PUBLIC_DIR / "index.html", media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/view")
async def view() -> FileResponse:
    """Preview-only reading view (rendered output without the editor)."""
    return FileResponse(PUBLIC_DIR / "view.html", media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/favicon.svg")
async def favicon() -> FileResponse:
    return FileResponse(
        PUBLIC_DIR / "favicon.svg",
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/md-theme.css")
async def md_theme_css() -> Response:
    return Response(content=_md_preview_css(), media_type="text/css", headers={"Cache-Control": "no-store"})


@app.post("/api/markdown")
async def markdown_preview(req: MarkdownRequest) -> dict[str, str]:
    return {"html": _externalize_links(MARKDOWN.render(req.text))}


def _validate_public_image_url(url: str) -> str:
    """Return the normalized host for an https image URL, or raise HTTP 400."""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid image URL") from exc
    host = (parsed.hostname or "").rstrip(".").lower()
    if (
        parsed.scheme != "https"
        or not host
        or port not in (None, 443)
        or parsed.username
        or parsed.password
    ):
        raise HTTPException(
            status_code=400,
            detail="Only https image URLs on port 443 without credentials are allowed",
        )
    return host


async def _ensure_public_host(host: str) -> None:
    """Reject hosts that resolve to loopback, private, link-local or reserved IPs."""
    try:
        infos = await asyncio.to_thread(
            socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM
        )
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Could not resolve image host: {host}") from exc
    if not infos:
        raise HTTPException(status_code=400, detail=f"Could not resolve image host: {host}")
    for info in infos:
        raw_ip = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Image host resolved to an invalid address") from exc
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise HTTPException(
                status_code=400,
                detail="Image host resolves to a non-public address",
            )


@app.get("/api/assets/fetch")
async def fetch_asset(url: str) -> dict[str, Any]:
    """Download a raster image from a public https host into workspace/assets."""
    current = url
    data = b""
    content_type = ""
    source_host = ""
    try:
        async with httpx.AsyncClient(follow_redirects=False, timeout=30.0) as client:
            for _ in range(IMAGE_MAX_REDIRECTS + 1):
                host = _validate_public_image_url(current)
                await _ensure_public_host(host)
                async with client.stream(
                    "GET",
                    current,
                    headers={"User-Agent": "msra-notes/1.0 (public-domain image fetch)"},
                ) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise HTTPException(status_code=502, detail="Image redirect had no target")
                        current = urljoin(current, location)
                        continue
                    response.raise_for_status()
                    source_host = host
                    content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if content_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
                        raise HTTPException(status_code=400, detail=f"Unsupported image type: {content_type or 'unknown'}")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > IMAGE_MAX_BYTES:
                            raise HTTPException(status_code=400, detail="Image exceeds the 10 MiB limit")
                        chunks.append(chunk)
                    data = b"".join(chunks)
                    break
            else:
                raise HTTPException(status_code=400, detail="Too many image redirects")
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Could not download image: {exc}") from exc

    detected = _detect_image_type(data)
    if not detected or detected[1] != content_type:
        raise HTTPException(status_code=400, detail="Downloaded content is not a valid raster image")

    ext, media_type = detected
    digest = hashlib.sha256(data).hexdigest()[:24]
    filename = f"{digest}.{ext}"
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    target = ASSETS_DIR / filename
    if not target.exists():
        target.write_bytes(data)
    logger.info("Fetched image asset %s (%d bytes) from %s", filename, len(data), source_host)
    return {
        "path": f"/assets/{filename}",
        "file": f"{OPENCODE_WORKSPACE_DIR.rstrip('/')}/assets/{filename}",
        "local_file": str(target),
        "content_type": media_type,
        "bytes": len(data),
        "source_url": url,
    }


@app.get("/assets/{filename}")
async def asset(filename: str) -> FileResponse:
    if not _ASSET_NAME_RE.match(filename):
        raise HTTPException(status_code=404, detail="Not found")
    path = ASSETS_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    media_type = _ASSET_MEDIA[filename.rsplit(".", 1)[1]]
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/rendered.html")
async def rendered(theme: str | None = None) -> Response:
    headers = {"Cache-Control": "no-store"}
    if RENDERED_FILE.exists():
        body = RENDERED_FILE.read_bytes()
        if body.strip():
            html = _externalize_links(apply_theme(body.decode("utf-8", errors="replace"), theme))
            return Response(content=html, media_type="text/html; charset=utf-8", headers=headers)
    return HTMLResponse(content=apply_theme(PLACEHOLDER_HTML, theme), headers=headers)


@app.get("/api/health")
async def health() -> dict[str, str]:
    up = False
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
            await client.get(f"{OPENCODE_URL}/")
        up = True
    except Exception:
        up = False
    return {"opencode": "up" if up else "down"}


@app.get("/api/notes")
async def get_notes() -> dict[str, Any]:
    return {"text": read_notes(), "history": git_history()}


@app.post("/api/update", status_code=202)
async def update_notes(req: UpdateRequest) -> dict[str, str]:
    await save_notes(req.text)
    return {"status": await enqueue_update()}


@app.post("/api/undo")
async def undo(req: UndoRequest | None = None) -> dict[str, bool]:
    if state.worker_running:
        raise HTTPException(status_code=409, detail="A render is in progress; try again when it finishes")
    include_notes = req.include_notes if req else False
    perform_undo(include_notes)
    set_status("idle")
    return {"ok": True}


@app.get("/api/events")
async def events(request: Request) -> StreamingResponse:
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
    state.subscribers.add(queue)
    logger.debug("SSE client connected (%d subscriber(s))", len(state.subscribers))

    async def stream():
        try:
            yield _sse({"type": "status", "status": state.status, "detail": state.detail})
            yield _sse({"type": "agent_log_snapshot", "lines": list(state.agent_log)[-AGENT_LOG_LIMIT:]})
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=SSE_KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield _sse(event)
        finally:
            state.subscribers.discard(queue)
            logger.debug("SSE client disconnected (%d subscriber(s))", len(state.subscribers))

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
