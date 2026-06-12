"""
Odoo Universal MCP Server
=========================
A standalone HTTP server that works with ANY AI client:

  ── MCP clients (Claude Desktop, Claude Code, Cursor, Zed, Continue.dev) ──
  POST /mcp                  — MCP JSON-RPC 2.0 endpoint

  ── DeepSeek built-in agent ──
  POST /chat                 — Stateless DeepSeek chat with agentic tool loop
  POST /chat/session         — Stateful multi-turn chat (server-side history)

  ── OpenAI-compatible (OpenAI SDK, LangChain, LlamaIndex, n8n, Flowise) ──
  POST /v1/chat/completions  — OpenAI chat completions format
  GET  /v1/models            — Model list (required by some clients)

  ── Utilities ──
  GET  /health               — Health check (Odoo + DeepSeek status)
  GET  /tools                — List all available tools
  GET  /mcp                  — Browser info page

Works with ANY Odoo version 8–19+ via XML-RPC. No module installation required.

Usage
-----
1. Copy .env.example → .env and fill in your settings.
2. pip install -r requirements.txt
3. python -m odoo_universal_mcp
"""
from __future__ import annotations
import csv
import io
import json
import logging
import os
import sys
import threading
import time
import xmlrpc.client
from datetime import datetime
from pathlib import Path

from flask import Flask, request, jsonify, Response, session, redirect, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import cfg
from .odoo_client import OdooClient
from .agent import DeepSeekAgent
from .tools import TOOL_DEFINITIONS, execute_tool, store_excel
from .chat_history import get_sessions, record_session, delete_session
from .projects import (get_projects, get_active_project, save_project,
                       update_active_project, switch_project as _switch_project,
                       delete_project as _delete_project)
from .auth import (login_required, api_auth_required, require_role,
                   verify_user, ensure_default_admin, get_all_users,
                   add_user, remove_user, change_password, set_active,
                   _load as _load_users)

# ── logging ───────────────────────────────────────────────────────────────────
# Allow enabling DEBUG via environment variable ODOO_MCP_DEBUG=1/true/yes
log_level = logging.DEBUG if os.getenv("ODOO_MCP_DEBUG", "").lower() in ("1", "true", "yes") else logging.INFO
logging.basicConfig(
  level=log_level,
  format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
_log = logging.getLogger("odoo_mcp")

# ── Flask app ─────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.json.ensure_ascii = False
app.secret_key = cfg.secret_key
# Trust one level of reverse-proxy headers (nginx → Flask over HTTP)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
# Keep sessions alive for 30 days and work correctly behind HTTPS proxy
app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 24 * 30  # 30 days
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Debug-only endpoints are enabled when ODOO_MCP_DEBUG is set.
def _debug_enabled() -> bool:
    return os.getenv("ODOO_MCP_DEBUG", "").lower() in ("1", "true", "yes")


@app.errorhandler(Exception)
def _handle_unhandled_exception(e):
    """Return JSON (never HTML) for any unhandled exception on AJAX/API routes."""
    _log.exception("Unhandled exception on %s %s", request.method, request.path)
    if request.is_json or request.path.startswith(('/chat', '/mcp', '/v1/', '/connect')):
        return jsonify({"error": str(e), "content": f"⚠️ Server error: {e}"}), 500
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    return jsonify({"error": str(e)}), 500


@app.errorhandler(404)
def _handle_404(e):
    if request.is_json or request.path.startswith(('/chat', '/mcp', '/v1/')):
        return jsonify({"error": "Not found", "path": request.path}), 404
    return e


@app.errorhandler(500)
def _handle_500(e):
    _log.error("500 error on %s %s: %s", request.method, request.path, e)
    return jsonify({"error": str(e), "content": f"⚠️ Server error: {e}"}), 500

# ── Per-session OdooClient pool ────────────────────────────────────────────────
# Key: "{url}|{db}|{username}"  →  (OdooClient, last_used_timestamp)
_odoo_pool: dict[str, tuple] = {}
_pool_lock  = threading.Lock()
_POOL_TTL   = 1800   # seconds idle before eviction (30 min)

# Persistent session store: {session_id: [messages]}
# Backed by individual JSON files in sessions_data/ so messages survive restarts
_SESSIONS_DIR = Path(__file__).parent / "sessions_data"
_SESSIONS_DIR.mkdir(exist_ok=True)
_sessions_lock = threading.Lock()


def _session_path(sid: str) -> Path:
    return _SESSIONS_DIR / f"{sid}.json"



@app.route('/debug/deepseek_last', methods=['GET'])
def _debug_deepseek_last():
    """Return the last DeepSeek request/response preview (debug only).

    Only available when `ODOO_MCP_DEBUG` is enabled to avoid exposing data in
    production. Returns JSON with keys: payload_keys, messages_preview,
    sanitized_headers, response_preview, status, status_code.
    """
    if not _debug_enabled():
        return jsonify({"error": "debug endpoints disabled"}), 403
    try:
        from .agent import _LAST_DEEPSEEK_CALL
        if not _LAST_DEEPSEEK_CALL:
            return jsonify({"status": "no_data"}), 204
        # Ensure serializable
        out = {
            "payload_keys": _LAST_DEEPSEEK_CALL.get("payload_keys"),
            "messages_preview": _LAST_DEEPSEEK_CALL.get("messages_preview"),
            "sanitized_headers": _LAST_DEEPSEEK_CALL.get("sanitized_headers"),
            "response_preview": _LAST_DEEPSEEK_CALL.get("response_preview"),
            "status": _LAST_DEEPSEEK_CALL.get("status"),
            "status_code": _LAST_DEEPSEEK_CALL.get("status_code"),
        }
        return jsonify(out)
    except Exception as e:
        _log.exception("Failed to return debug DeepSeek call: %s", e)
        return jsonify({"error": str(e)}), 500


def _load_session(sid: str) -> list:
    p = _session_path(sid)
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            return []
    return []


def _save_session(sid: str, messages: list):
    try:
        _session_path(sid).write_text(json.dumps(messages, ensure_ascii=False))
    except Exception as e:
        _log.warning("Failed to persist session %s: %s", sid, e)


class _SessionStore:
    """Dict-like store that persists messages to disk automatically."""

    def __getitem__(self, sid):
        with _sessions_lock:
            return _load_session(sid)

    def __setitem__(self, sid, messages):
        with _sessions_lock:
            _save_session(sid, messages)

    def get(self, sid, default=None):
        p = _session_path(sid)
        if p.exists():
            return _load_session(sid)
        return default

    def setdefault(self, sid, default):
        p = _session_path(sid)
        if p.exists():
            return _load_session(sid)
        with _sessions_lock:
            _save_session(sid, default)
        return default

    def pop(self, sid, *args):
        p = _session_path(sid)
        if p.exists():
            data = _load_session(sid)
            p.unlink(missing_ok=True)
            return data
        return args[0] if args else None

    def __contains__(self, sid):
        return _session_path(sid).exists()


_sessions = _SessionStore()


def _apply_project_to_session(project: dict | None):
    """Sync Flask session Odoo credentials from the active project."""
    if not project:
        return
    changed = False
    for proj_key, sess_key in (
        ("odoo_url", "odoo_url"),
        ("odoo_db", "odoo_db"),
        ("odoo_user", "odoo_user"),
        ("odoo_password", "odoo_password"),
    ):
        val = project.get(proj_key)
        if val and session.get(sess_key) != val:
            session[sess_key] = val
            changed = True
    if project.get("odoo_url"):
        session["setup_url"] = project["odoo_url"]
    if project.get("odoo_db"):
        session["setup_db"] = project["odoo_db"]
    if project.get("odoo_addons_path"):
        session["odoo_addons_path"] = project["odoo_addons_path"]
    if changed:
        session.modified = True


def get_odoo() -> OdooClient:
    """Return the OdooClient for the current user's session, creating one if needed."""
    username = session.get("username")
    if username:
        _apply_project_to_session(get_active_project(username))

    url      = (session.get("odoo_url")      or cfg.odoo_url      or "").rstrip("/")
    db       = (session.get("odoo_db")       or cfg.odoo_db       or "")
    username = (session.get("odoo_user") or session.get("username") or cfg.odoo_user or "")
    password = (session.get("odoo_password") or cfg.odoo_password or "")
    key      = f"{url}|{db}|{username}|{password}"
    _log.debug("get_odoo: url=%s db=%s user=%s", url, db, username)

    with _pool_lock:
        entry = _odoo_pool.get(key)
        if entry:
            _odoo_pool[key] = (entry[0], time.time())   # refresh TTL
            return entry[0]
        client = OdooClient(url=url, db=db, username=username, password=password)
        _odoo_pool[key] = (client, time.time())
        _log.info("Pool: new client for %s@%s  pool_size=%d", username, db, len(_odoo_pool))
        return client


def _pool_cleanup_worker():
    """Background thread: evict idle OdooClient connections every 5 minutes."""
    while True:
        time.sleep(300)
        now = time.time()
        with _pool_lock:
            stale = [k for k, (_, ts) in _odoo_pool.items() if now - ts > _POOL_TTL]
            for k in stale:
                del _odoo_pool[k]
                _log.info("Pool: evicted idle connection %s", k)


def _active_system_prompt() -> str:
    """Return base system prompt + project-specific business context if available."""
    base = cfg.system_prompt
    try:
        username = session.get("username")
        project  = get_active_project(username) if username else None

        # Inject configured GitHub repo so the AI uses it as source of truth
        repo   = (project or {}).get("github_repo",   "") or cfg.github_repo   or ""
        branch = (project or {}).get("github_branch", "") or cfg.github_branch or "main"
        if repo:
            base += (
                f"\n\nGitHub Configuration (use this as the source of truth):\n"
                f"  Repository: {repo}\n"
                f"  Branch: {branch}\n"
                f"  Remote URL: https://github.com/{repo}.git\n"
            )

        if project:
            base += (
                f"\n\nCONNECTED ODOO DATABASE (live connection — use tools to query it):\n"
                f"  Project: {project.get('name', '')}\n"
                f"  Server URL: {project.get('odoo_url', '')}\n"
                f"  Database: {project.get('odoo_db', '')}\n"
                f"  User: {project.get('odoo_user', session.get('username', ''))}\n"
                f"When the user asks which database you are using, answer with the above.\n"
                f"Never say you lack database access — you have live Odoo XML-RPC tools.\n"
            )
            if project.get("system_prompt_extra"):
                base += project["system_prompt_extra"]
    except Exception:
        pass
    return base


def _build_extra_cfg() -> dict:
    """Build a per-user config dict from the active Flask session + project.

    Values here override the global ``cfg`` singleton inside tool functions so
    that concurrent users each operate on their own Odoo instance, addons path,
    and git credentials rather than sharing a single global state.
    """
    username = session.get("username", "")
    project  = get_active_project(username) if username else None

    odoo_url = (
        (project or {}).get("odoo_url")
        or session.get("odoo_url")
        or cfg.odoo_url
        or ""
    ).rstrip("/")

    return {
        "odoo_addons_path": (
            (project or {}).get("odoo_addons_path")
            or session.get("odoo_addons_path")
            or cfg.odoo_addons_path
            or ""
        ),
        "odoo_browser_url": (
            (project or {}).get("odoo_public_url")
            or odoo_url
        ),
        "odoo_bin":    cfg.odoo_bin,
        "odoo_python": cfg.odoo_python,
        "github_token":    (project or {}).get("github_token")    or cfg.github_token    or "",
        "github_repo":     (project or {}).get("github_repo")     or cfg.github_repo     or "",
        "github_branch":   (project or {}).get("github_branch")   or cfg.github_branch   or "main",
        "git_user_name":   cfg.git_user_name  or "",
        "git_user_email":  cfg.git_user_email or "",
    }


def make_agent() -> DeepSeekAgent:
    active_db = session.get("odoo_db") or cfg.odoo_db
    return DeepSeekAgent(
        api_key=cfg.deepseek_api_key,
        api_base=cfg.deepseek_api_base,
        model=cfg.deepseek_model,
        temperature=cfg.temperature,
        max_tokens=cfg.max_tokens,
        max_iterations=cfg.max_iterations,
        client=get_odoo(),
        allow_mutations=cfg.allow_mutations,
        blocked_models=cfg.blocked_models,
        system_prompt=_active_system_prompt(),
        schema_db=active_db,
        extra_cfg=_build_extra_cfg(),
    )


def make_direct_agent() -> DeepSeekAgent:
    """Create a direct DeepSeek agent with no system prompt and no tools."""
    return DeepSeekAgent(
        api_key=cfg.deepseek_api_key,
        api_base=cfg.deepseek_api_base,
        model=cfg.deepseek_model,
        temperature=cfg.temperature,
        max_tokens=cfg.max_tokens,
        max_iterations=cfg.max_iterations,
        client=get_odoo(),
        allow_mutations=False,
        blocked_models=[],
        system_prompt="",
        use_tools=False,
        schema_db="",
        extra_cfg=_build_extra_cfg(),
    )


def route_agent(message: str, client) -> tuple:
    """Classify message → pick agent profile → return (agent, task_type, label)."""
    from .router import classify_task, get_profile
    task_type = classify_task(message)
    profile   = get_profile(task_type)
    _log.info("Router: '%s…' → task_type=%s  agent=%s  model=%s",
              message[:60], task_type, profile['label'], profile['model'])
    agent = DeepSeekAgent(
        api_key=cfg.deepseek_api_key,
        api_base=cfg.deepseek_api_base,
        model=profile['model'],
        temperature=profile['temperature'],
        max_tokens=profile['max_tokens'],
        max_iterations=profile['max_iterations'],
        client=client,
        allow_mutations=cfg.allow_mutations,
        blocked_models=cfg.blocked_models,
        system_prompt=_active_system_prompt(),
        use_tools=profile['use_tools'],
        schema_db=session.get("odoo_db") or cfg.odoo_db,
        extra_cfg=_build_extra_cfg(),
    )
    return agent, task_type, profile['label']


# ─────────────────────────── /login  /logout  /admin ─────────────────────────



_SPLIT_CSS = """
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;
          min-height:100vh;display:flex}}
    /* ── Left panel ── */
    .lp{{flex:1;background:#0a0a0f;color:#e2e8f0;display:flex;flex-direction:column;
         justify-content:center;padding:3.5rem 4rem;position:relative;overflow:hidden}}
    .lp::before{{content:'';position:absolute;top:-120px;left:-120px;width:400px;height:400px;
                 background:radial-gradient(circle,rgba(99,102,241,.18) 0%,transparent 70%);
                 pointer-events:none}}
    .lp::after{{content:'';position:absolute;bottom:-80px;right:-80px;width:320px;height:320px;
                background:radial-gradient(circle,rgba(139,92,246,.12) 0%,transparent 70%);
                pointer-events:none}}
    .lp-brand{{display:flex;align-items:center;gap:.6rem;margin-bottom:3rem}}
    .lp-brand-dot{{width:32px;height:32px;border-radius:8px;
                   background:linear-gradient(135deg,#6366f1,#8b5cf6);
                   display:flex;align-items:center;justify-content:center;
                   font-size:.75rem;font-weight:800;color:#fff;letter-spacing:-.5px}}
    .lp-brand-name{{font-size:1rem;font-weight:700;color:#fff}}
    .lp h1{{font-size:2.1rem;font-weight:800;line-height:1.22;margin-bottom:.75rem;
             background:linear-gradient(135deg,#fff 40%,#a5b4fc);
             -webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text}}
    .lp-sub{{color:#64748b;font-size:.92rem;line-height:1.6;margin-bottom:2.8rem;max-width:420px}}
    .feature{{display:flex;align-items:flex-start;gap:.9rem;margin-bottom:1.5rem}}
    .feature-icon{{width:36px;height:36px;border-radius:9px;flex-shrink:0;
                   display:flex;align-items:center;justify-content:center;font-size:1rem}}
    .fi-blue{{background:rgba(99,102,241,.15)}}
    .fi-purple{{background:rgba(139,92,246,.15)}}
    .fi-green{{background:rgba(34,197,94,.12)}}
    .fi-orange{{background:rgba(249,115,22,.12)}}
    .feature-text h3{{font-size:.88rem;font-weight:600;color:#e2e8f0;margin-bottom:.2rem}}
    .feature-text p{{font-size:.78rem;color:#475569;line-height:1.5}}
    .lp-quote{{margin-top:3rem;padding:1.1rem 1.4rem;border-left:3px solid #6366f1;
               background:rgba(99,102,241,.06);border-radius:0 8px 8px 0;max-width:440px}}
    .lp-quote p{{font-size:.78rem;color:#94a3b8;line-height:1.6;font-style:italic}}
    .lp-quote span{{display:block;margin-top:.5rem;font-size:.72rem;color:#6366f1;font-weight:600}}
    /* ── Right panel ── */
    .rp{{width:420px;flex-shrink:0;background:#fff;display:flex;flex-direction:column;
         justify-content:center;padding:3rem 2.8rem}}
    .rp h2{{font-size:1.35rem;font-weight:700;color:#111;margin-bottom:.3rem}}
    .rp-sub{{font-size:.82rem;color:#6b7280;margin-bottom:1.8rem}}
    .rp-sub strong{{color:#6366f1}}
    label{{display:block;font-size:.78rem;color:#374151;font-weight:500;
           margin-bottom:.3rem;margin-top:1rem}}
    input[type=text],input[type=url],input[type=password],input[type=email]{{
      width:100%;border:1px solid #d1d5db;border-radius:8px;
      padding:.62rem .9rem;color:#111;font-size:.88rem;outline:none;
      transition:border-color .15s;background:#fafafa}}
    input:focus{{border-color:#6366f1;background:#fff;box-shadow:0 0 0 3px rgba(99,102,241,.1)}}
    .btn{{width:100%;background:#6366f1;color:#fff;border:none;border-radius:8px;
          padding:.75rem;font-size:.95rem;cursor:pointer;font-weight:600;margin-top:1.5rem;
          transition:background .15s;letter-spacing:.01em}}
    .btn:hover{{background:#4f46e5}}
    .error{{background:#fef2f2;border:1px solid #fecaca;color:#dc2626;
            border-radius:7px;padding:.55rem .85rem;margin-bottom:.8rem;
            font-size:.82rem;line-height:1.4}}
    .back{{display:block;text-align:center;margin-top:1rem;font-size:.78rem;
           color:#9ca3af;text-decoration:none;transition:color .12s}}
    .back:hover{{color:#6366f1}}
    .step-badge{{display:flex;align-items:center;gap:.4rem;margin-bottom:1.6rem}}
    .step{{width:24px;height:3px;border-radius:2px;background:#e5e7eb}}
    .step.active{{background:#6366f1}}
    .step.done{{background:#22c55e}}
    .divider{{display:flex;align-items:center;gap:.7rem;margin:1.2rem 0}}
    .divider hr{{flex:1;border:none;border-top:1px solid #e5e7eb}}
    .divider span{{font-size:.73rem;color:#9ca3af}}
    .google-btn{{display:flex;align-items:center;justify-content:center;gap:.65rem;
                 width:100%;border:1.5px solid #e0e0e0;border-radius:8px;
                 padding:.68rem;font-size:.9rem;font-weight:500;color:#3c4043;
                 background:#fff;cursor:pointer;text-decoration:none;
                 transition:border-color .15s,box-shadow .15s;margin-top:.6rem}}
    .google-btn:hover{{border-color:#6366f1;box-shadow:0 0 0 3px rgba(99,102,241,.08)}}
    .google-btn svg{{flex-shrink:0}}
    .or-divider{{display:flex;align-items:center;gap:.7rem;margin:1.3rem 0 .4rem}}
    .or-divider hr{{flex:1;border:none;border-top:1px solid #e5e7eb}}
    .or-divider span{{font-size:.73rem;color:#9ca3af;font-weight:500}}
    @media(max-width:700px){{
      body{{flex-direction:column}}
      .lp{{padding:2rem 1.5rem;flex:none}}
      .lp h1{{font-size:1.5rem}}
      .rp{{width:100%;padding:2rem 1.5rem}}
    }}"""

_SETUP_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Cognitive AI — Connect to Odoo</title>
  <style>{css}</style>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.8.0/styles/github-dark.min.css">
  <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.8.0/highlight.min.js"></script>
</head>
<body>
  <!-- Left panel -->
  <div class="lp">
    <div class="lp-brand">
      <div class="lp-brand-dot">AI</div>
      <span class="lp-brand-name">Cognitive AI</span>
    </div>
    <h1>Your AI Odoo Expert</h1>
    <p class="lp-sub">From quick answers to full development — just chat with your AI assistant that understands your business.</p>
    <div class="feature">
      <div class="feature-icon fi-blue">⚡</div>
      <div class="feature-text">
        <h3>Instant Insights</h3>
        <p>Get answers, pull reports from your Odoo data in seconds.</p>
      </div>
    </div>
    <div class="feature">
      <div class="feature-icon fi-purple">🗣</div>
      <div class="feature-text">
        <h3>Configure in English</h3>
        <p>Set up configurations by describing them.</p>
      </div>
    </div>
    <div class="feature">
      <div class="feature-icon fi-green">🛠</div>
      <div class="feature-text">
        <h3>Build Features Fast</h3>
        <p>Developers build customisations by chatting. AI implements, you review and ship.</p>
      </div>
    </div>
    <div class="feature">
      <div class="feature-icon fi-orange">📈</div>
      <div class="feature-text">
        <h3>Scale Your Agency</h3>
        <p>Deliver more projects without hiring, multiply your team's output.</p>
      </div>
    </div>
    <div class="lp-quote">
      <p>"Cognitive AI is faster now. Projects that took weeks now take days. AI is a game changer."</p>
      <span>— Odoo Consultant</span>
    </div>
  </div>
  <!-- Right panel -->
  <div class="rp">
    <div class="step-badge">
      <div class="step active"></div>
      <div class="step"></div>
    </div>
    <h2>Connect to Odoo</h2>
    <p class="rp-sub">Enter your Odoo server details to get started</p>
    {{error}}
    <form method="POST" action="/setup">
      <label>Odoo Server URL</label>
      <input type="url" name="odoo_url" value="{{odoo_url}}"
             placeholder="https://mycompany.odoo.com" autofocus required>
      <label>Database Name</label>
      <input type="text" name="odoo_db" value="{{odoo_db}}"
             placeholder="mydb" required>
      <button class="btn" type="submit">Continue →</button>
    </form>
  </div>
</body>
</html>""".format(css=_SPLIT_CSS, logo_url="/logo.gif")

_LOGIN_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Cognitive AI — Sign In</title>
  <style>{css}</style>
</head>
<body>
  <!-- Left panel -->
  <div class="lp">
    <div class="lp-brand">
      <div class="lp-brand-dot">AI</div>
      <span class="lp-brand-name">Cognitive AI</span>
    </div>
    <h1>Your AI Odoo Expert</h1>
    <p class="lp-sub">From quick answers to full development — just chat with your AI assistant that understands your business.</p>
    <div class="feature">
      <div class="feature-icon fi-blue">⚡</div>
      <div class="feature-text">
        <h3>Instant Insights</h3>
        <p>Get answers, pull reports from your Odoo data in seconds.</p>
      </div>
    </div>
    <div class="feature">
      <div class="feature-icon fi-purple">🗣</div>
      <div class="feature-text">
        <h3>Configure in English</h3>
        <p>Set up configurations by describing them.</p>
      </div>
    </div>
    <div class="feature">
      <div class="feature-icon fi-green">🛠</div>
      <div class="feature-text">
        <h3>Build Features Fast</h3>
        <p>Developers build customisations by chatting. AI implements, you review and ship.</p>
      </div>
    </div>
    <div class="feature">
      <div class="feature-icon fi-orange">📈</div>
      <div class="feature-text">
        <h3>Scale Your Agency</h3>
        <p>Deliver more projects without hiring, multiply your team's output.</p>
      </div>
    </div>
    <div class="lp-quote">
      <p>"Cognitive AI is faster now. Projects that took weeks now take days. AI is a game changer."</p>
      <span>— Odoo Consultant</span>
    </div>
  </div>
  <!-- Right panel -->
  <div class="rp">
    <h2>Log in to your account</h2>
    <p class="rp-sub" style="margin-bottom:1.6rem">Welcome back — sign in to continue</p>
    {{error}}
    <form method="POST" action="/login">
      <label>Username / Email / Phone</label>
      <input type="text" name="email" autofocus autocomplete="username" required
             placeholder="Enter your username">
      <label>Password</label>
      <input type="password" name="password" autocomplete="current-password"
             required placeholder="••••••••">
      <button class="btn" type="submit">Log In</button>
    </form>
    {{google_button}}
  </div>
</body>
</html>""".format(css=_SPLIT_CSS, logo_url="/logo.gif")

_ADMIN_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>User Management</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;padding:2rem}}
    h1{{margin-bottom:1.5rem;font-size:1.3rem}}
    table{{width:100%;border-collapse:collapse;margin-bottom:2rem}}
    th,td{{border:1px solid #30363d;padding:.5rem .8rem;text-align:left;font-size:.85rem}}
    th{{background:#161b22;color:#8b949e}}
    .badge{{border-radius:4px;padding:2px 8px;font-size:.75rem}}
    .admin{{background:#1a3a1a;color:#56d364}}.user{{background:#1f3a5f;color:#79c0ff}}
    .readonly{{background:#3d2a00;color:#e3b341}}
    form.inline{{display:inline}}
    input[type=text],input[type=password],select{{background:#0d1117;border:1px solid #30363d;
      border-radius:4px;padding:.35rem .6rem;color:#e6edf3;font-size:.85rem}}
    button{{background:#238636;color:#fff;border:none;border-radius:4px;
            padding:.35rem .8rem;cursor:pointer;font-size:.85rem}}
    button.danger{{background:#b91c1c}}
    button:hover{{opacity:.85}}
    .card{{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:1.5rem;max-width:500px}}
    h2{{font-size:1rem;margin-bottom:1rem;color:#8b949e}}
    .row{{display:flex;gap:.5rem;margin-bottom:.6rem;align-items:center}}
    .row label{{width:100px;font-size:.82rem;color:#8b949e}}
    nav{{margin-bottom:1.5rem}}
    nav a{{color:#58a6ff;text-decoration:none;margin-right:1rem;font-size:.85rem}}
  </style>
</head>
<body>
  <nav><a href="/chat">← Back to Chat</a><a href="/logout">Logout</a></nav>
  <h1>👥 User Management</h1>

  <table>
    <tr><th>Username</th><th>Role</th><th>Created</th><th>Status</th><th>Actions</th></tr>
    {user_rows}
  </table>

  <div class="card">
    <h2>Add New User</h2>
    <form method="POST" action="/admin/users/add">
      <div class="row"><label>Username</label><input type="text" name="username" required></div>
      <div class="row"><label>Password</label><input type="password" name="password" required></div>
      <div class="row"><label>Role</label>
        <select name="role">
          <option value="user">user</option>
          <option value="admin">admin</option>
          <option value="readonly">readonly</option>
        </select>
      </div>
      <button type="submit">Add User</button>
    </form>
  </div>
</body>
</html>"""


@app.get("/setup")
def setup_page():
    if session.get("username"):
        return redirect("/chat")
    return Response(_SETUP_HTML.format(
        odoo_url=cfg.odoo_url or "",
        odoo_db=cfg.odoo_db or "",
        error="",
    ), content_type="text/html")


@app.get("/logo.gif")
def serve_logo():
    path = Path(__file__).parent / "CognitiveForce.gif"
    return Response(path.read_bytes(), content_type="image/gif",
                    headers={"Cache-Control": "public, max-age=86400"})


@app.post("/setup")
def setup_post():
    url = request.form.get("odoo_url", "").strip().rstrip("/")
    db  = request.form.get("odoo_db",  "").strip()
    if not url or not db:
        err = '<div class="error">Both fields are required.</div>'
        return Response(_SETUP_HTML.format(odoo_url=url, odoo_db=db, error=err),
                        content_type="text/html", status=400)
    session["setup_url"] = url
    session["setup_db"]  = db
    return redirect("/login")


_GOOGLE_BTN_HTML = """
    <div class="or-divider"><hr><span>OR</span><hr></div>
    <a href="/login/google" class="google-btn">
      <svg width="18" height="18" viewBox="0 0 48 48">
        <path fill="#EA4335" d="M24 9.5c3.54 0 6.71 1.22 9.21 3.6l6.85-6.85C35.9 2.38 30.47 0 24 0 14.62 0 6.51 5.38 2.56 13.22l7.98 6.19C12.43 13.72 17.74 9.5 24 9.5z"/>
        <path fill="#4285F4" d="M46.98 24.55c0-1.57-.15-3.09-.38-4.55H24v9.02h12.94c-.58 2.96-2.26 5.48-4.78 7.18l7.73 6c4.51-4.18 7.09-10.36 7.09-17.65z"/>
        <path fill="#FBBC05" d="M10.53 28.59c-.48-1.45-.76-2.99-.76-4.59s.27-3.14.76-4.59l-7.98-6.19C.92 16.46 0 20.12 0 24c0 3.88.92 7.54 2.56 10.78l7.97-6.19z"/>
        <path fill="#34A853" d="M24 48c6.48 0 11.93-2.13 15.89-5.81l-7.73-6c-2.18 1.48-4.97 2.31-8.16 2.31-6.26 0-11.57-4.22-13.47-9.91l-7.98 6.19C6.51 42.62 14.62 48 24 48z"/>
      </svg>
      Continue with Google
    </a>"""

_GOOGLE_BTN_DISABLED = ""


def _google_btn():
    return _GOOGLE_BTN_HTML


@app.get("/login")
def login_page():
    if session.get("username") and not request.args.get("next"):
        return redirect("/chat")
    # Use session values if set (from /setup flow), otherwise fall back to env config
    if not session.get("setup_db"):
        session["setup_url"] = cfg.odoo_url or ""
        session["setup_db"]  = cfg.odoo_db  or ""
    return Response(_LOGIN_HTML.format(
        db_name=session["setup_db"],
        odoo_url=session["setup_url"],
        error="",
        google_button=_google_btn(),
    ), content_type="text/html")


@app.post("/login")
def login_post():
    username = request.form.get("email", "").strip()
    password = request.form.get("password", "")

    def _err(msg):
        return Response(_LOGIN_HTML.format(
            db_name="", odoo_url="",
            error=f'<div class="error">{msg}</div>',
            google_button=_google_btn(),
        ), content_type="text/html", status=401)

    if not username or not password:
        return _err("Please enter your username and password.")

    # ── Validate against local user store ──────────────────────────────
    user = verify_user(username, password)
    if not user:
        return _err("Invalid username or password.")

    session["username"]  = user["username"]
    session["role"]      = user["role"]
    session.permanent    = True
    _log.info("Login: %s role=%s", user["username"], user["role"])
    return redirect(request.args.get("next") or "/chat")


@app.get("/logout")
def logout():
    user = session.pop("username",      None)
    url  = session.pop("odoo_url",      None)
    db   = session.pop("odoo_db",       None)
    session.pop("role",          None)
    session.pop("uid",           None)
    session.pop("odoo_password", None)
    session.pop("setup_url",     None)
    session.pop("setup_db",      None)

    # Evict this user's pool entry immediately on logout
    if user and url and db:
        key = f"{url.rstrip('/')}|{db}|{user}"
        with _pool_lock:
            if _odoo_pool.pop(key, None):
                _log.info("Pool: evicted on logout — %s", key)

    if user:
        _log.info("Logout: %s", user)
    return redirect("/login")


# ─────────────────────────── Google OAuth ─────────────────────────────────────

def _get_google_oauth():
    """Lazy-create the Google OAuth client (only when credentials are configured)."""
    if not cfg.google_client_id or not cfg.google_client_secret:
        return None
    try:
        from authlib.integrations.flask_client import OAuth as _OAuth
        _oa = _OAuth(app)
        return _oa.register(
            name="google",
            client_id=cfg.google_client_id,
            client_secret=cfg.google_client_secret,
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": "openid email profile"},
        )
    except ImportError:
        _log.warning("authlib not installed — Google OAuth unavailable. Run: pip install authlib")
        return None


@app.get("/login/google")
def google_login():
    google = _get_google_oauth()
    if not google:
        return redirect("/login")
    redirect_uri = (cfg.google_redirect_uri
                    or url_for("google_callback", _external=True, _scheme="https"))
    return google.authorize_redirect(redirect_uri)


@app.get("/login/google/callback")
def google_callback():
    from .auth import add_oauth_user
    google = _get_google_oauth()
    if not google:
        return redirect("/login")
    try:
        token = google.authorize_access_token()
        user_info = token.get("userinfo") or {}
        email = (user_info.get("email") or "").strip().lower()
        name  = user_info.get("name") or email
        if not email:
            return redirect("/login")
        user = add_oauth_user(email, name, provider="google")
        session["username"] = user["username"]
        session["role"]     = user["role"]
        session.permanent   = True
        _log.info("Google login: %s", email)
        return redirect("/chat")
    except Exception as e:
        _log.warning("Google OAuth callback error: %s", e)
        return redirect("/login")


@app.post("/connect/test")
def connect_test():
    """AJAX: test Odoo URL + DB reachability without touching the session."""
    data = request.get_json(silent=True) or {}
    url  = data.get("url", "").strip().rstrip("/")
    db   = data.get("db",  "").strip()
    if not url or not db:
        return jsonify(ok=False, error="URL and database name are required.")
    try:
        common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common", allow_none=True)
        ver = common.version()
        return jsonify(ok=True, db=db, server_version=ver.get("server_version", ""))
    except Exception as e:
        return jsonify(ok=False, error=str(e))


@app.post("/connect/login")
def connect_login():
    """AJAX: validate Odoo credentials, store session, return JSON."""
    data     = request.get_json(silent=True) or {}
    url      = data.get("url",      "").strip().rstrip("/")
    db       = data.get("db",       "").strip()
    email    = data.get("email",    "").strip()
    password = data.get("password", "")
    if not all([url, db, email, password]):
        return jsonify(ok=False, error="All fields are required.")
    try:
        common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common", allow_none=True)
        uid = common.authenticate(db, email, password, {})
    except Exception as e:
        _log.warning("connect_login Odoo error: %s", e)
        return jsonify(ok=False, error=f"Cannot reach Odoo: {e}")
    if not uid:
        return jsonify(ok=False, error=f"Invalid email or password for database '{db}'.")
    try:
        models = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object", allow_none=True)
        is_admin = models.execute_kw(db, uid, password, "res.users", "has_group", ["base.group_system"])
        role = "admin" if is_admin else "user"
    except Exception:
        role = "user"
    # Keep original app identity stable across project additions
    if not session.get("username"):
        session["username"] = email
    session["odoo_user"]     = email
    session["role"]          = role
    session["uid"]           = uid
    session["odoo_url"]      = url
    session["odoo_db"]       = db
    session["odoo_password"] = password
    session["setup_url"]     = url
    session["setup_db"]      = db
    session.permanent        = True
    _log.info("connect_login: %s uid=%s role=%s db=%s", email, uid, role, db)
    return jsonify(ok=True, role=role)


@app.get("/admin/users")
@login_required
@require_role("admin")
def admin_users():
    users = get_all_users()
    rows = ""
    for u in users:
        badge = f'<span class="badge {u["role"]}">{u["role"]}</span>'
        status = "Active" if u["active"] else '<span style="color:#f85149">Disabled</span>'
        actions = f"""
          <form class="inline" method="POST" action="/admin/users/remove">
            <input type="hidden" name="username" value="{u['username']}">
            <button class="danger" onclick="return confirm('Remove {u["username"]}?')">Remove</button>
          </form>
          <form class="inline" method="POST" action="/admin/users/toggle">
            <input type="hidden" name="username" value="{u['username']}">
            <input type="hidden" name="active" value="{'0' if u['active'] else '1'}">
            <button>{'Disable' if u['active'] else 'Enable'}</button>
          </form>"""
        rows += f"<tr><td>{u['username']}</td><td>{badge}</td><td>{u['created_at'][:10]}</td><td>{status}</td><td>{actions}</td></tr>"
    return Response(_ADMIN_HTML.format(user_rows=rows or "<tr><td colspan=5>No users</td></tr>"),
                    content_type="text/html")


@app.post("/admin/users/add")
@login_required
@require_role("admin")
def admin_add_user():
    add_user(request.form["username"], request.form["password"], request.form.get("role", "user"))
    return redirect("/admin/users")


@app.post("/admin/users/remove")
@login_required
@require_role("admin")
def admin_remove_user():
    remove_user(request.form["username"])
    return redirect("/admin/users")


@app.post("/admin/users/toggle")
@login_required
@require_role("admin")
def admin_toggle_user():
    set_active(request.form["username"], request.form.get("active") == "1")
    return redirect("/admin/users")


# ─────────────────────────────── /health ─────────────────────────────────────

@app.get("/health")
@login_required
def health():
    result = {
        "status": "ok",
        "timestamp": datetime.utcnow().isoformat(),
        "config": cfg.to_dict(),
        "odoo": {},
        "deepseek": {},
    }

    # Odoo connectivity
    try:
        odoo   = get_odoo()
        ver    = odoo.server_version()
        uid    = odoo.authenticate()
        result["odoo"] = {
            "status":       "connected",
            "server_version": ver.get("server_version", "unknown"),
            "uid":          uid,
        }
    except Exception as e:
        result["odoo"] = {"status": "error", "error": str(e)}
        result["status"] = "degraded"

    # DeepSeek connectivity (only if API key is set)
    if cfg.deepseek_api_key:
        try:
            agent = make_agent()
            agent.test_connection()
            result["deepseek"] = {"status": "connected", "model": cfg.deepseek_model}
        except Exception as e:
            result["deepseek"] = {"status": "error", "error": str(e)}
            result["status"] = "degraded"
    else:
        result["deepseek"] = {"status": "no_api_key"}

    try:
        from .bill_image import ocr_available
        ocr_ok, ocr_msg = ocr_available()
        result["bill_ocr"] = {"status": "ready" if ocr_ok else "unavailable", "detail": ocr_msg}
        if not ocr_ok:
            result["status"] = "degraded"
    except Exception as e:
        result["bill_ocr"] = {"status": "error", "error": str(e)}

    return jsonify(result)


# ─────────────────────────────── /tools ──────────────────────────────────────

@app.get("/tools")
@login_required
def list_tools():
    tools = [
        {"name": t["function"]["name"],
         "description": t["function"].get("description", "")}
        for t in TOOL_DEFINITIONS
    ]
    return jsonify({"count": len(tools), "tools": tools})


# ────────────────────────── /admin/config (GET + POST) ───────────────────────

def _env_file_path():
    return Path(__file__).parent / ".env"

def _update_env_and_reload(updates: dict):
    """Write changed keys to .env and hot-reload cfg in memory (no restart needed)."""
    ep = _env_file_path()
    lines = ep.read_text().splitlines() if ep.exists() else []
    pending = {k: v for k, v in updates.items() if v is not None and v != "***"}

    new_lines = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            k = s.split("=", 1)[0].strip()
            if k in pending:
                new_lines.append(f"{k}={pending.pop(k)}")
                continue
        new_lines.append(line)
    for k, v in pending.items():
        new_lines.append(f"{k}={v}")

    ep.write_text("\n".join(new_lines) + "\n")

    odoo_changed = False
    for k, v in updates.items():
        if not v or v == "***":
            continue
        if   k == "ODOO_URL":          cfg.odoo_url = v;          odoo_changed = True
        elif k == "ODOO_DB":           cfg.odoo_db = v;           odoo_changed = True
        elif k == "ODOO_USER":         cfg.odoo_user = v;         odoo_changed = True
        elif k == "ODOO_PASSWORD":     cfg.odoo_password = v;     odoo_changed = True
        elif k == "DEEPSEEK_API_KEY":  cfg.deepseek_api_key = v
        elif k == "DEEPSEEK_MODEL":    cfg.deepseek_model = v
        elif k == "DEEPSEEK_API_BASE": cfg.deepseek_api_base = v
        elif k == "MAX_ITERATIONS":
            try: cfg.max_iterations = int(v)
            except ValueError: pass
        elif k == "ALLOW_MUTATIONS":
            cfg.allow_mutations = v.lower() in ("1", "true", "yes")
        elif k == "GITHUB_TOKEN":      cfg.github_token = v
        elif k == "GITHUB_REPO":       cfg.github_repo = v
        elif k == "GITHUB_BRANCH":     cfg.github_branch = v
        elif k == "GIT_USER_NAME":     cfg.git_user_name = v
        elif k == "GIT_USER_EMAIL":    cfg.git_user_email = v

    if odoo_changed:
        # Clear pool entries that used the old cfg defaults so they reconnect fresh
        with _pool_lock:
            _odoo_pool.clear()
        _log.info("Pool: cleared after config change")


@app.get("/admin/config")
@login_required
@require_role("admin")
def admin_config_get():
    """Return current config as JSON; passwords/tokens are masked."""
    def m(v): return "***" if v else ""
    return jsonify({
        "ODOO_URL":          cfg.odoo_url,
        "ODOO_DB":           cfg.odoo_db,
        "ODOO_USER":         cfg.odoo_user,
        "ODOO_PASSWORD":     m(cfg.odoo_password),
        "DEEPSEEK_API_KEY":  m(cfg.deepseek_api_key),
        "DEEPSEEK_MODEL":    cfg.deepseek_model,
        "DEEPSEEK_API_BASE": cfg.deepseek_api_base,
        "MAX_ITERATIONS":    str(cfg.max_iterations),
        "ALLOW_MUTATIONS":   "true" if cfg.allow_mutations else "false",
        "GITHUB_TOKEN":      m(cfg.github_token),
        "GITHUB_REPO":       cfg.github_repo,
        "GITHUB_BRANCH":     cfg.github_branch,
        "GIT_USER_NAME":     cfg.git_user_name,
        "GIT_USER_EMAIL":    cfg.git_user_email,
    })


@app.post("/admin/config/save")
@login_required
@require_role("admin")
def admin_config_save():
    """Persist config to .env and hot-reload in memory. Admin only."""
    body = request.get_json(silent=True) or {}
    try:
        _update_env_and_reload(body)
        return jsonify({"success": True})
    except Exception as e:
        _log.exception("Config save error")
        return jsonify({"error": str(e)}), 500


@app.get("/github/status")
@login_required
def github_status():
    """Return GitHub connection status for the current session/project."""
    username = session.get("username", "")
    project  = get_active_project(username) if username else None

    token  = (project or {}).get("github_token",  "") or cfg.github_token  or ""
    repo   = (project or {}).get("github_repo",   "") or cfg.github_repo   or ""
    branch = (project or {}).get("github_branch", "") or cfg.github_branch or "main"
    name   = cfg.git_user_name  or ""
    email  = cfg.git_user_email or ""

    connected = bool(token and repo)

    if connected:
        try:
            import urllib.request as _ur
            owner_repo = repo.replace("https://github.com/", "").rstrip(".git")
            api_url    = f"https://api.github.com/repos/{owner_repo}"
            req = _ur.Request(api_url, headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "odoo-mcp",
            })
            with _ur.urlopen(req, timeout=5) as resp:
                import json as _j
                data = _j.loads(resp.read())
                repo_full = data.get("full_name", repo)
                private   = data.get("private", False)
                reachable = True
        except Exception as _e:
            repo_full = repo
            private   = False
            reachable = False
            _log.warning("GitHub status check failed: %s", _e)
    else:
        repo_full = repo
        private   = False
        reachable = False

    return jsonify({
        "connected":  connected,
        "reachable":  reachable,
        "repo":       repo_full,
        "branch":     branch,
        "git_name":   name,
        "git_email":  email,
        "token_set":  bool(token),
    })


@app.get("/github/modules")
@login_required
def github_modules():
    """List Odoo modules in the connected GitHub repo (dirs containing __manifest__.py)."""
    import urllib.request as _ur
    username = session.get("username", "")
    project  = get_active_project(username) if username else None
    token  = (project or {}).get("github_token", "") or cfg.github_token or ""
    repo   = (project or {}).get("github_repo",  "") or cfg.github_repo  or ""
    branch = (project or {}).get("github_branch","") or cfg.github_branch or "main"

    if not repo:
        return jsonify({"modules": [], "error": "No repo configured"})

    owner_repo = repo.replace("https://github.com/", "").rstrip("/").removesuffix(".git")
    api_url    = f"https://api.github.com/repos/{owner_repo}/git/trees/{branch}?recursive=1"
    headers    = {"Accept": "application/vnd.github+json", "User-Agent": "odoo-mcp"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = _ur.Request(api_url, headers=headers)
        with _ur.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        _log.warning("github_modules fetch failed: %s", e)
        return jsonify({"modules": [], "error": str(e)})

    modules = set()
    for item in data.get("tree", []):
        path = item.get("path", "")
        if path.endswith("/__manifest__.py") or path.endswith("/__openerp__.py"):
            parts = path.split("/")
            if len(parts) == 2:
                modules.add(parts[0])

    return jsonify({"modules": sorted(modules), "repo": owner_repo, "branch": branch})


@app.get("/setup/github")
@login_required
def setup_github_get():
    """Return current GitHub config for the sidebar modal — only requires login."""
    def m(v): return "***" if v else ""
    username = session.get("username", "")
    project  = get_active_project(username) if username else None
    token  = (project or {}).get("github_token",  "") or cfg.github_token  or ""
    repo   = (project or {}).get("github_repo",   "") or cfg.github_repo   or ""
    branch = (project or {}).get("github_branch", "") or cfg.github_branch or "main"
    return jsonify({
        "GITHUB_TOKEN":   m(token),
        "GITHUB_REPO":    repo,
        "GITHUB_BRANCH":  branch,
        "GIT_USER_NAME":  cfg.git_user_name  or "",
        "GIT_USER_EMAIL": cfg.git_user_email or "",
    })


@app.post("/setup/github")
@login_required
def setup_github():
    """Save GitHub/Git config during setup flow — only requires login, not admin."""
    body = request.get_json(silent=True) or {}
    allowed = {"GITHUB_TOKEN", "GITHUB_REPO", "GITHUB_BRANCH", "GIT_USER_NAME", "GIT_USER_EMAIL"}
    filtered = {k: v for k, v in body.items() if k in allowed}
    try:
        _update_env_and_reload(filtered)
        # Also persist github details into the active project
        if session.get("username"):
            fields = {}
            if "GITHUB_REPO"   in filtered: fields["github_repo"]   = filtered["GITHUB_REPO"]
            if "GITHUB_BRANCH" in filtered: fields["github_branch"] = filtered["GITHUB_BRANCH"]
            if fields:
                update_active_project(session["username"], fields)
        # Update the actual git remote in the addons directory to stay in sync
        new_repo = filtered.get("GITHUB_REPO", "").strip()
        if new_repo and cfg.odoo_addons_path and os.path.isdir(cfg.odoo_addons_path):
            import subprocess as _sp
            token   = filtered.get("GITHUB_TOKEN") or cfg.github_token or ""
            new_url = (
                f"https://oauth2:{token}@github.com/{new_repo}.git"
                if token else
                f"https://github.com/{new_repo}.git"
            )
            _sp.run(["git", "remote", "set-url", "origin", new_url],
                    cwd=cfg.odoo_addons_path, capture_output=True)
            _log.info("Git remote updated to %s in %s", new_repo, cfg.odoo_addons_path)
        elif new_repo and cfg.odoo_addons_path and not os.path.isdir(cfg.odoo_addons_path):
            _log.warning("Skipping git remote update — addons path does not exist: %s", cfg.odoo_addons_path)
        return jsonify({"success": True})
    except Exception as e:
        _log.exception("GitHub setup save error")
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────── /projects ───────────────────────────────────

@app.get("/projects")
@login_required
def projects_list():
    username = session["username"]
    _apply_project_to_session(get_active_project(username))
    return jsonify({"projects": get_projects(username)})


@app.post("/projects/save")
@login_required
def projects_save():
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    username = session["username"]
    project = {
        "name": name,
        "odoo_url":          session.get("odoo_url", ""),
        "odoo_db":           session.get("odoo_db", ""),
        "odoo_user":         session.get("odoo_user", session.get("username", "")),
        "odoo_password":     session.get("odoo_password", ""),
        "github_repo":       body.get("github_repo", cfg.github_repo),
        "github_branch":     body.get("github_branch", cfg.github_branch),
        "odoo_addons_path":  body.get("odoo_addons_path", cfg.odoo_addons_path),
    }
    save_project(username, project)
    _log.info("Project saved: %s for %s", name, username)
    return jsonify({"ok": True})


@app.post("/projects/switch")
@login_required
def projects_switch():
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    username = session["username"]
    project = _switch_project(username, name)
    if not project:
        return jsonify({"error": f"Project '{name}' not found"}), 404
    # Update session with new project's connection details
    old_key = f"{session.get('odoo_url','').rstrip('/')}|{session.get('odoo_db','')}|{session.get('odoo_user', session.get('username',''))}"
    _apply_project_to_session(project)

    # Evict entire pool so a fresh connection is made for the new project
    with _pool_lock:
        _odoo_pool.pop(old_key, None)
        _odoo_pool.clear()   # clear all to avoid any stale entries
    _log.info("Switched to project '%s' db=%s for %s", name, project["odoo_db"], username)

    # Trigger schema re-index for the new project in background
    def _reindex():
        try:
            from .schema_indexer import index_schema
            client = OdooClient(
                url=project["odoo_url"],
                db=project["odoo_db"],
                username=project.get("odoo_user", "admin"),
                password=project.get("odoo_password", "admin"),
            )
            n = index_schema(client, project["odoo_db"])
            _log.info("Schema RAG: indexed %d models for project '%s'", n, name)
        except Exception as _e:
            _log.warning("Schema RAG: index failed for project '%s' — %s", name, _e)

    threading.Thread(target=_reindex, daemon=True, name=f"schema-{name}").start()

    return jsonify({"ok": True, "project": project})


@app.post("/projects/delete")
@login_required
def projects_delete():
    body = request.get_json(silent=True) or {}
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name required"}), 400
    _delete_project(session["username"], name)
    return jsonify({"ok": True})


# ─────────────────────────── /sessions/history ───────────────────────────────

def _active_project_name() -> str:
    username = session.get("username", "")
    proj = get_active_project(username) if username else None
    return (proj or {}).get("name", session.get("odoo_db") or cfg.odoo_db or "default")


@app.get("/sessions/history")
@login_required
def sessions_history():
    return jsonify({"sessions": get_sessions(session["username"], _active_project_name())})


@app.post("/sessions/record")
@login_required
def sessions_record():
    body = request.get_json(silent=True) or {}
    sid   = (body.get("session_id") or "").strip()
    title = (body.get("title") or "").strip()
    count = int(body.get("msg_count", 0))
    if not sid or not title:
        return jsonify({"error": "session_id and title required"}), 400
    record_session(session["username"], _active_project_name(), sid, title, count)
    return jsonify({"ok": True})


@app.delete("/sessions/history/<session_id>")
@login_required
def sessions_delete(session_id: str):
    delete_session(session["username"], _active_project_name(), session_id)
    return jsonify({"ok": True})


# ─────────────────────────────── /chat ───────────────────────────────────────

@app.get("/chat")
def chat_ui():
    """Browser chat UI — accessible unauthenticated; shows New Project modal when not logged in."""
    username      = session.get("username", "")
    is_logged_in  = bool(username)
    is_admin      = session.get("role") == "admin"
    if is_logged_in:
        _apply_project_to_session(get_active_project(username))
    # Prefer display_name (set for Google OAuth users) over raw username/email
    _udata        = (_load_users().get(username) or {}) if username else {}
    display_name  = _udata.get("display_name") or username
    initials      = ("".join(p[0].upper() for p in display_name.split()[:2]) or display_name[:2].upper()) if display_name else "?"
    connected_db  = session.get("odoo_db") or cfg.odoo_db or ""
    active_proj   = get_active_project(username) if is_logged_in else None
    active_proj_name = (active_proj or {}).get("name", connected_db or "No Project")

    _confirm_msg = "Sign out and disconnect from Odoo?"
    if is_logged_in:
        _sidebar_auth_btn = (
            '<a class="sb-link sb-logout" href="/logout"'
            f' onclick="return confirm(\'{_confirm_msg}\')">🚪 Logout</a>'
        )
    else:
        _sidebar_auth_btn = (
            '<button class="sb-link" onclick="openSetupDB()"'
            ' style="color:#6366f1;font-weight:600">🔌 Connect to Odoo</button>'
        )

    if not is_logged_in:
        _welcome_html = (
            '<div class="wlc-icon"><img src="/logo.gif" alt="Cognitive AI"></div>'
            '<h2 style="color:#6366f1">Connect to Odoo</h2>'
            '<p>Enter your Odoo server details and credentials to start chatting.</p>'
            '<div class="wlc-chips">'
            '<button class="wlc-chip" style="background:#ede9fe;border-color:#c4b5fd;color:#4338ca;font-weight:600" onclick="openSetupDB()">🔌 Connect Now</button>'
            '</div>'
        )
        _input_placeholder = "Connect to Odoo first — click ⚙ New Project above…"
        _input_disabled    = "disabled"
        _input_hint        = 'Click <strong>⚙ New Project</strong> in the top bar to connect to Odoo'
    else:
        _welcome_html = (
            '<div class="wlc-icon"><img src="/logo.gif" alt="Cognitive AI"></div>'
            '<h2>Your Odoo Assistant, Ask Queries ?</h2>'
            '<p>Start a conversation by typing a message below</p>'
            '<p style="margin-top:.4rem">I can help you to explore Odoo Modules, Reports and your daily tasks.</p>'
            ''
        )
        _input_placeholder = "Ask anything about your Odoo data…"
        _input_disabled    = ""
        _input_hint        = "Enter to send · Shift+Enter for new line"

    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Cognitive AI – Odoo Assistant</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;background:#fff;color:#1a1a1a;height:100vh;display:flex;overflow:hidden}}

    /* ── Sidebar ── */
    #sidebar{{width:240px;min-width:240px;background:#f9f9fb;border-right:1px solid #e5e7eb;display:flex;flex-direction:column;height:100vh;transition:transform .2s}}
    #sidebar.collapsed{{transform:translateX(-240px);position:absolute;z-index:200}}
    .sb-brand{{padding:1rem 1rem .75rem;display:flex;align-items:center;gap:.6rem;border-bottom:1px solid #e5e7eb}}
    .sb-logo{{display:flex;align-items:center;flex-shrink:0;overflow:hidden}}
    .sb-logo img{{width:72px;height:auto;display:block}}
    .sb-brand-name{{font-size:.9rem;font-weight:700;color:#1a1a1a}}
    .sb-brand-sub{{font-size:.68rem;color:#9ca3af;margin-top:1px}}
    .sb-new{{margin:10px 10px 0;background:#fff;border:1px solid #e0e0e0;border-radius:8px;color:#555;font-size:.82rem;padding:.55rem .8rem;cursor:pointer;display:flex;align-items:center;gap:.5rem;transition:background .15s;width:calc(100% - 20px)}}
    .sb-new:hover{{background:#f3f4f6;border-color:#d1d5db;color:#111}}
    .sb-new kbd{{margin-left:auto;background:#f3f4f6;border:1px solid #d1d5db;border-radius:4px;padding:1px 5px;font-size:.7rem;color:#888;font-family:inherit}}
    .sb-section{{padding:.6rem 1rem .3rem;font-size:.65rem;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#9ca3af}}
    #sb-history{{flex:1;overflow-y:auto;padding:0 8px}}
    #sb-history::-webkit-scrollbar{{width:4px}}
    #sb-history::-webkit-scrollbar-thumb{{background:#d1d5db;border-radius:2px}}
    .sb-item{{display:flex;align-items:center;gap:.4rem;padding:.5rem .6rem;border-radius:6px;cursor:pointer;font-size:.8rem;color:#555;transition:all .12s;margin-bottom:2px}}
    .sb-item:hover{{background:#f3f4f6;color:#111}}
    .sb-item.active{{background:#ede9fe;color:#4338ca;border:1px solid #c4b5fd}}
    .sb-item-icon{{font-size:.75rem;flex-shrink:0}}
    .sb-item-name{{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .sb-item-del{{display:none;font-size:.65rem;color:#9ca3af;padding:1px 4px;border-radius:3px;cursor:pointer;flex-shrink:0}}
    .sb-item:hover .sb-item-del{{display:block}}
    .sb-item-del:hover{{color:#dc2626;background:#fef2f2}}
    .sb-bottom{{border-top:1px solid #e5e7eb;padding:.7rem .7rem}}
    .sb-link{{display:flex;align-items:center;gap:.5rem;padding:.4rem .5rem;border-radius:6px;font-size:.78rem;color:#666;cursor:pointer;text-decoration:none;background:none;border:none;width:100%;transition:all .12s}}
    .sb-link:hover{{color:#111;background:#f3f4f6}}
    .sb-avatar{{display:flex;align-items:center;gap:.5rem;padding:.4rem .5rem;border-radius:6px;margin-top:4px}}
    .sb-av-circle{{width:26px;height:26px;background:#e5e7eb;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:.72rem;font-weight:700;color:#555;flex-shrink:0}}
    .sb-av-name{{font-size:.78rem;color:#444;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .sb-logout{{color:#b91c1c!important}}
    .sb-logout:hover{{color:#dc2626!important;background:#fef2f2!important}}

    /* ── Main ── */
    #main{{flex:1;display:flex;flex-direction:column;height:100vh;overflow:hidden;background:#fff}}
    #topbar{{height:44px;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;padding:0 1rem;gap:.6rem;flex-shrink:0;background:#fff}}
    .tb-ham{{background:none;border:none;color:#888;cursor:pointer;padding:.25rem;border-radius:4px;font-size:1rem;line-height:1}}
    .tb-ham:hover{{color:#111;background:#f3f4f6}}
    #tb-title{{font-size:.85rem;font-weight:600;color:#374151;flex:1;margin-left:.2rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .tb-badge{{background:#f3f4f6;border:1px solid #e0e0e0;color:#9ca3af;font-size:.65rem;padding:2px 7px;border-radius:8px}}
    .tb-link{{color:#9ca3af;font-size:.75rem;text-decoration:none;padding:.2rem .4rem;border-radius:4px;transition:color .12s}}
    .tb-link:hover{{color:#111;background:#f3f4f6}}
    .tb-new{{background:#fff;border:1px solid #e0e0e0;color:#555;border-radius:6px;padding:.3rem .7rem;font-size:.75rem;cursor:pointer;transition:all .12s;white-space:nowrap}}
    .tb-new:hover{{background:#f3f4f6;color:#111}}
    .tb-setup{{background:#6366f1;border:none;color:#fff;border-radius:6px;padding:.3rem .8rem;font-size:.75rem;cursor:pointer;transition:background .15s;white-space:nowrap;font-weight:600}}
    .tb-setup:hover{{background:#4f46e5}}

    /* ── Messages ── */
    #messages{{flex:1;overflow-y:auto;padding:1.5rem 1rem;display:flex;flex-direction:column;gap:.9rem;background:#fff}}
    #messages::-webkit-scrollbar{{width:4px}}
    #messages::-webkit-scrollbar-thumb{{background:#d1d5db;border-radius:2px}}

    /* ── Welcome ── */
    #welcome{{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:2rem 1rem;text-align:center}}
    .wlc-icon{{display:flex;align-items:center;justify-content:center;margin:0 auto 1rem}}
    .wlc-icon img{{width:220px;height:auto;display:block}}
    #welcome h2{{font-size:1.4rem;font-weight:700;color:#1a1a1a;margin-bottom:.4rem}}
    #welcome p{{font-size:.85rem;color:#6b7280;max-width:360px;line-height:1.5}}
    .wlc-chips{{display:flex;flex-wrap:wrap;gap:.5rem;justify-content:center;margin-top:1.2rem;max-width:520px}}
    .wlc-chip{{background:#f9f9fb;border:1px solid #e5e7eb;border-radius:20px;padding:.4rem .9rem;font-size:.78rem;color:#555;cursor:pointer;transition:all .15s}}
    .wlc-chip:hover{{background:#f3f4f6;border-color:#d1d5db;color:#111}}

    /* ── Message bubbles ── */
    .msg-row{{display:flex;gap:.65rem;max-width:720px;width:100%}}
    .msg-row.user{{align-self:flex-end;flex-direction:row-reverse}}
    .msg-row.assistant,.msg-row.error{{align-self:flex-start}}
    .msg-av{{width:28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:.75rem;flex-shrink:0;margin-top:2px}}
    .msg-av.user-av{{background:#e5e7eb;color:#555;font-weight:700;font-size:.7rem}}
    .msg-av.ai-av{{background:linear-gradient(135deg,#6366f1,#8b5cf6);font-size:.6rem;font-weight:700;color:#fff;letter-spacing:.02em}}
    .msg-body{{display:flex;flex-direction:column;gap:.25rem;max-width:calc(100% - 36px)}}
    .msg-bubble{{padding:.65rem .9rem;border-radius:12px;line-height:1.6;white-space:pre-wrap;word-break:break-word;font-size:.88rem}}
    .msg-row.user .msg-bubble{{background:#6366f1;border:none;color:#fff;border-radius:12px 12px 2px 12px}}
    .msg-row.assistant .msg-bubble{{background:#f3f4f6;border:1px solid #e5e7eb;color:#1a1a1a;border-radius:2px 12px 12px 12px}}
    .msg-row.error .msg-bubble{{background:#fef2f2;border:1px solid #fecaca;color:#dc2626;border-radius:12px}}
    .msg-meta{{font-size:.68rem;color:#9ca3af;padding:0 .2rem}}
    .tool-info{{font-size:.72rem;color:#9ca3af;margin-top:.2rem;padding:0 .2rem}}
    .open-btn{{display:inline-block;margin-top:.4rem;margin-right:.3rem;background:#ede9fe;color:#6366f1;border:1px solid #c4b5fd;border-radius:6px;padding:.28rem .75rem;font-size:.78rem;cursor:pointer;text-decoration:none}}
    .open-btn:hover{{background:#ddd6fe;color:#4338ca}}
    .dl-btn{{display:inline-block;margin-top:.4rem;margin-right:.3rem;background:#f0fdf4;color:#16a34a;border:1px solid #bbf7d0;border-radius:6px;padding:.28rem .75rem;font-size:.78rem;cursor:pointer;text-decoration:none}}
    .dl-btn:hover{{background:#dcfce7;color:#15803d}}
    .user-img{{max-width:220px;max-height:160px;border-radius:8px;display:block;margin-top:.4rem}}
    .data-table-wrapper{{width:100%;overflow-x:auto;overflow-y:hidden;margin-top:1rem;padding-bottom:.25rem}}
    .data-table{{min-width:1200px;border-collapse:collapse;font-size:.85rem;table-layout:auto}}
    .data-table th,.data-table td{{border:1px solid #d1d5db;padding:.45rem .55rem;text-align:left;min-width:140px}}
    .data-table th{{background:#f3f4f6;color:#111;font-weight:600;white-space:nowrap}}
    .data-table td{{white-space:normal;word-break:break-word}}
    .data-table tr:nth-child(even) td{{background:#fafafc}}

    /* ── Typing ── */
    .typing-bubble{{background:#f3f4f6;border:1px solid #e5e7eb;border-radius:2px 12px 12px 12px;padding:.6rem .9rem;display:flex;gap:4px;align-items:center}}
    .dot{{width:6px;height:6px;background:#9ca3af;border-radius:50%;animation:blink 1.2s infinite}}
    .dot:nth-child(2){{animation-delay:.25s}}.dot:nth-child(3){{animation-delay:.5s}}
    @keyframes blink{{0%,80%,100%{{opacity:.25}}40%{{opacity:1}}}}

    /* ── Attach bar ── */
    .attach-bar{{background:#fff;padding:.3rem 1rem;display:flex;align-items:center;gap:.5rem;font-size:.78rem;color:#6b7280;border-top:1px solid #f0f0f0}}
    .attach-bar input[type=file]{{display:none}}
    .attach-label{{cursor:pointer;background:#f9f9fb;border:1px solid #e0e0e0;border-radius:6px;padding:.22rem .65rem;color:#555;font-size:.75rem;transition:all .12s}}
    .attach-label:hover{{background:#f3f4f6;color:#111;border-color:#d1d5db}}
    .file-badge{{background:#eff6ff;color:#2563eb;border-radius:4px;padding:1px 7px;font-size:.72rem}}
    .img-preview{{height:36px;border-radius:4px;vertical-align:middle;margin-right:4px}}

    /* ── Input area ── */
    #input-area{{padding:.75rem 1rem 1rem;background:#fff;flex-shrink:0}}
    .input-wrap{{position:relative;background:#fff;border:1px solid #e0e0e0;border-radius:12px;display:flex;align-items:flex-end;transition:border-color .15s;padding:.4rem .4rem .4rem .75rem}}
    .input-wrap:focus-within{{border-color:#6366f1;box-shadow:0 0 0 3px rgba(99,102,241,.08)}}
    #input{{flex:1;background:transparent;border:none;outline:none;color:#1a1a1a;font-size:.9rem;resize:none;line-height:1.5;max-height:140px;padding:.35rem 0;font-family:inherit}}
    #input::placeholder{{color:#9ca3af}}
    #send{{background:#6366f1;color:#fff;border:none;border-radius:8px;width:36px;height:36px;cursor:pointer;display:flex;align-items:center;justify-content:center;flex-shrink:0;transition:background .15s;align-self:flex-end;margin-bottom:0}}
    #send:hover{{background:#4f46e5}}
    #send:disabled{{background:#e5e7eb;color:#9ca3af;cursor:not-allowed}}
    #stop{{background:#f43f5e;color:#fff;border:none;border-radius:50%;width:34px;height:34px;cursor:pointer;display:flex;align-items:center;justify-content:center;flex-shrink:0;margin-left:.5rem;margin-bottom:0;display:none}}
    #stop:disabled{{background:#fca5a5;color:#fff;opacity:.6;cursor:not-allowed}}
    .input-hint{{font-size:.68rem;color:#9ca3af;text-align:center;margin-top:.35rem}}

    /* ── Config modal ── */
    .cfg-overlay{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:1000;align-items:center;justify-content:center}}
    .cfg-overlay.open{{display:flex}}
    .cfg-modal{{background:#fff;border:1px solid #e5e7eb;border-radius:12px;width:500px;max-width:calc(100vw - 2rem);max-height:calc(100vh - 4rem);overflow-y:auto;display:flex;flex-direction:column;box-shadow:0 20px 60px rgba(0,0,0,.15)}}
    .cfg-hd{{padding:1rem 1.2rem;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;justify-content:space-between}}
    .cfg-hd h2{{font-size:.9rem;font-weight:700;color:#1a1a1a;margin:0}}
    .cfg-x{{background:none;border:none;color:#9ca3af;font-size:1rem;cursor:pointer;padding:.2rem .5rem;border-radius:4px}}
    .cfg-x:hover{{color:#1a1a1a;background:#f3f4f6}}
    .cfg-body{{padding:1.1rem 1.2rem;display:flex;flex-direction:column;gap:1rem}}
    .cfg-sec{{font-size:.65rem;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:#9ca3af;margin-bottom:.45rem;padding-bottom:.25rem;border-bottom:1px solid #f0f0f0}}
    .cfg-row{{display:flex;flex-direction:column;gap:.2rem;margin-bottom:.5rem}}
    .cfg-row label{{font-size:.75rem;color:#374151}}
    .cfg-row input,.cfg-row select{{background:#fff;border:1px solid #e0e0e0;border-radius:6px;padding:.4rem .7rem;color:#1a1a1a;font-size:.82rem;outline:none;width:100%;transition:border-color .15s}}
    .cfg-row input:focus,.cfg-row select:focus{{border-color:#6366f1;box-shadow:0 0 0 3px rgba(99,102,241,.08)}}
    .cfg-row.chk{{flex-direction:row;align-items:center;gap:.5rem}}
    .cfg-row.chk label{{font-size:.82rem;color:#374151;margin:0;cursor:pointer}}
    .cfg-row.chk input{{width:auto}}
    .cfg-ft{{padding:.8rem 1.2rem;border-top:1px solid #e5e7eb;display:flex;justify-content:flex-end;gap:.5rem}}
    .cfg-cancel{{background:#f9f9fb;color:#555;border:1px solid #e0e0e0;border-radius:6px;padding:.4rem .9rem;cursor:pointer;font-size:.82rem}}
    .cfg-cancel:hover{{background:#f3f4f6;color:#111}}
    .cfg-save{{background:#6366f1;color:#fff;border:none;border-radius:6px;padding:.4rem 1.1rem;cursor:pointer;font-size:.82rem;font-weight:600}}
    .cfg-save:hover:not(:disabled){{background:#4f46e5}}
    .cfg-save:disabled{{opacity:.4;cursor:not-allowed}}
    .cfg-ok{{background:#f0fdf4;border:1px solid #bbf7d0;color:#16a34a;border-radius:6px;padding:.4rem .8rem;font-size:.78rem;margin:.4rem 1.2rem 0}}
    .cfg-err{{background:#fef2f2;border:1px solid #fecaca;color:#dc2626;border-radius:6px;padding:.4rem .8rem;font-size:.78rem;margin:.4rem 1.2rem 0}}

    /* ── New Project modal ── */
    .sdb-overlay{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:2000;align-items:center;justify-content:center}}
    .sdb-overlay.open{{display:flex}}
    .sdb-modal{{background:#111;border-radius:16px;width:520px;max-width:calc(100vw - 2rem);max-height:calc(100vh - 3rem);overflow-y:auto;box-shadow:0 32px 80px rgba(0,0,0,.7);position:relative}}
    .sdb-close{{position:absolute;top:1rem;right:1rem;background:none;border:none;color:#555;font-size:1.1rem;cursor:pointer;line-height:1;padding:.2rem .4rem;border-radius:4px}}
    .sdb-close:hover{{color:#ddd;background:#222}}
    .sdb-head{{padding:1.6rem 1.8rem .2rem}}
    .sdb-title{{font-size:1.25rem;font-weight:700;color:#fff;margin-bottom:.3rem}}
    .sdb-sub{{font-size:.82rem;color:#888;line-height:1.4}}
    .sdb-body{{padding:1.4rem 1.8rem 1.8rem;display:flex;flex-direction:column;gap:1rem}}
    .sdb-field{{display:flex;flex-direction:column;gap:.4rem}}
    .sdb-field label{{font-size:.82rem;font-weight:600;color:#ccc;display:flex;align-items:center;gap:.3rem}}
    .sdb-field input{{background:#1c1c1c;border:1px solid #2a2a2a;border-radius:10px;padding:.75rem 1rem;color:#fff;font-size:.95rem;outline:none;width:100%;transition:border-color .15s}}
    .sdb-field input:focus{{border-color:#6366f1;background:#1e1e2e}}
    .sdb-field input::placeholder{{color:#444}}
    .sdb-actions{{display:flex;gap:.7rem;margin-top:.3rem}}
    .sdb-btn-primary{{flex:1;background:#6366f1;color:#fff;border:none;border-radius:10px;padding:.75rem 1rem;font-size:.9rem;font-weight:600;cursor:pointer;transition:background .15s}}
    .sdb-btn-primary:hover:not(:disabled){{background:#4f46e5}}
    .sdb-btn-primary:disabled{{opacity:.5;cursor:not-allowed}}
    .sdb-btn-back{{background:#1c1c1c;color:#aaa;border:1px solid #2a2a2a;border-radius:10px;padding:.75rem 1rem;font-size:.9rem;cursor:pointer;transition:all .15s}}
    .sdb-btn-back:hover{{background:#222;color:#fff}}
    .sdb-msg{{border-radius:8px;padding:.55rem .9rem;font-size:.8rem;display:none}}
    .sdb-msg.ok{{display:block;background:#0d2e0d;border:1px solid #1a4a1a;color:#4ade80}}
    .sdb-msg.err{{display:block;background:#2e0d0d;border:1px solid #4a1a1a;color:#f87171}}
    .sdb-step{{display:none;flex-direction:column;gap:1rem}}
    .sdb-step.active{{display:flex}}
    .sdb-divider{{height:1px;background:#1c1c1c;margin:.2rem 0}}

    a{{color:#6366f1;text-decoration:none}} a:hover{{text-decoration:underline}}
    select option{{background:#fff}}

    /* ── Right panel (GitHub modules) ── */
    #rpanel{{width:220px;min-width:220px;background:#f9f9fb;border-left:1px solid #e5e7eb;display:none;flex-direction:column;height:100vh;overflow:hidden;flex-shrink:0}}
    #rpanel.visible{{display:flex}}
    .rp-head{{padding:.85rem 1rem .6rem;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;justify-content:space-between}}
    .rp-head-title{{font-size:.78rem;font-weight:700;color:#374151;display:flex;align-items:center;gap:.4rem}}
    .rp-repo-badge{{font-size:.65rem;color:#6366f1;background:#ede9fe;border-radius:4px;padding:1px 6px;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:180px}}
    .rp-branch-badge{{font-size:.62rem;color:#16a34a;background:#f0fdf4;border:1px solid #bbf7d0;border-radius:4px;padding:1px 6px;margin-left:.3rem}}
    .rp-search{{padding:.5rem .7rem;border-bottom:1px solid #f0f0f0}}
    .rp-search input{{width:100%;background:#fff;border:1px solid #e0e0e0;border-radius:6px;padding:.3rem .55rem;font-size:.75rem;color:#374151;outline:none}}
    .rp-search input:focus{{border-color:#6366f1}}
    .rp-list{{flex:1;overflow-y:auto;padding:.4rem .5rem}}
    .rp-list::-webkit-scrollbar{{width:3px}}
    .rp-list::-webkit-scrollbar-thumb{{background:#d1d5db;border-radius:2px}}
    .rp-mod{{display:flex;align-items:center;gap:.4rem;padding:.38rem .5rem;border-radius:5px;cursor:pointer;font-size:.75rem;color:#374151;transition:all .1s;margin-bottom:1px}}
    .rp-mod:hover{{background:#ede9fe;color:#4338ca}}
    .rp-mod-icon{{font-size:.7rem;flex-shrink:0;color:#9ca3af}}
    .rp-mod-name{{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}}
    .rp-empty{{padding:1.5rem .8rem;text-align:center;font-size:.75rem;color:#9ca3af;line-height:1.6}}
    .rp-loading{{padding:1.5rem .8rem;text-align:center;font-size:.75rem;color:#9ca3af}}
    .rp-count{{font-size:.65rem;color:#9ca3af;margin-left:auto}}

    /* ── GitHub status ── */
    .gh-status-bar{{display:flex;align-items:center;gap:.45rem;padding:.4rem .5rem;border-radius:6px;font-size:.75rem;color:#555;cursor:default;margin-bottom:2px}}
    .gh-dot{{width:8px;height:8px;border-radius:50%;flex-shrink:0}}
    .gh-dot-loading{{background:#d1d5db;animation:gh-pulse 1.2s infinite}}
    .gh-dot-ok{{background:#22c55e}}
    .gh-dot-warn{{background:#f59e0b}}
    .gh-dot-err{{background:#ef4444}}
    @keyframes gh-pulse{{0%,100%{{opacity:.4}}50%{{opacity:1}}}}
    .gh-status-label{{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}}

    /* ── Project switcher ── */
    .proj-wrap{{position:relative;padding:6px 8px 0}}
    .proj-btn{{display:flex;align-items:center;gap:.4rem;width:100%;background:#f3f4f6;border:1px solid #e0e0e0;border-radius:8px;padding:.45rem .65rem;cursor:pointer;font-size:.8rem;color:#374151;transition:all .15s;text-align:left}}
    .proj-btn:hover{{background:#ede9fe;border-color:#c4b5fd;color:#4338ca}}
    .proj-btn-name{{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}}
    .proj-btn-chevron{{flex-shrink:0;transition:transform .15s;color:#9ca3af}}
    .proj-btn-chevron.open{{transform:rotate(180deg)}}
    .proj-dd{{display:none;position:absolute;top:calc(100% - 2px);left:8px;right:8px;background:#fff;border:1px solid #e0e0e0;border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.12);z-index:500;overflow:hidden}}
    .proj-dd.open{{display:block}}
    .proj-dd-item{{display:flex;align-items:center;gap:.45rem;padding:.5rem .75rem;cursor:pointer;font-size:.8rem;color:#374151;transition:background .1s}}
    .proj-dd-item:hover{{background:#f3f4f6}}
    .proj-dd-item.active{{background:#ede9fe;color:#4338ca;font-weight:600}}
    .proj-dd-item-name{{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .proj-dd-del{{color:#dc2626;font-size:.7rem;padding:1px 5px;border-radius:3px;cursor:pointer;opacity:.6}}
    .proj-dd-del:hover{{opacity:1;background:#fef2f2}}
    .proj-dd-add{{display:flex;align-items:center;gap:.4rem;padding:.5rem .75rem;cursor:pointer;font-size:.78rem;color:#6366f1;border-top:1px solid #f0f0f0;transition:background .1s;font-weight:600}}
    .proj-dd-add:hover{{background:#ede9fe}}
    /* ── Code block styling ───────────────────────────────────────── */
    pre.code-block, pre code{{background:#0f1724;color:#e6eef8;padding:12px;border-radius:8px;overflow:auto;font-family:SFMono-Regular,Menlo,Monaco,Consolas,monospace;font-size:0.9rem;line-height:1.45}}
    pre.code-block{{margin:0 0 .8rem 0}}
    pre.code-block .lang-label{{display:block;color:#9ca3af;font-size:.75rem;margin-bottom:6px}}
    code.inline{{background:#f3f4f6;padding:2px 6px;border-radius:6px;font-family:SFMono-Regular,Menlo,monospace}}
  </style>
</head>
<body>

  <!-- ── Sidebar ─────────────────────────────────────────────────────── -->
  <aside id="sidebar">
    <div class="sb-brand">
      <div>
        <div class="sb-brand-name">Cognitive AI</div>
      </div>
    </div>

    <!-- Project switcher -->
    <div class="proj-wrap" id="projWrap">
      <button class="proj-btn" onclick="toggleProjDD()" id="projBtn">
        <span>🗄</span>
        <span class="proj-btn-name" id="projBtnName">{active_proj_name}</span>
        <svg class="proj-btn-chevron" id="projChevron" width="12" height="12" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><polyline points="2,4 6,8 10,4"/></svg>
      </button>
      <div class="proj-dd" id="projDD"></div>
    </div>

    <button class="sb-new" onclick="newSession()">
      New Chat
    </button>

    <div class="sb-section">Recent</div>
    <div id="sb-history"></div>

    <div class="sb-bottom">
      <a class="sb-link" href="/rag" target="_blank">📚 Knowledge Base</a>
      {'<button class="sb-link" onclick="openDbConfig()" style="display: none;">🗄 DB Config</button>' if is_logged_in else ''}
      <div id="gh-status-bar" class="gh-status-bar" title="Click to edit GitHub config" onclick="openGithubConfig()" style="display:none;cursor:pointer">
        <span id="gh-dot" class="gh-dot gh-dot-loading"></span>
        <span id="gh-label" class="gh-status-label"></span>
      </div>
      {_sidebar_auth_btn}
      <div class="sb-avatar">
        <div class="sb-av-circle">{initials}</div>
        <div class="sb-av-name">{'<span style="color:#9ca3af;font-size:.72rem">Not connected</span>' if not is_logged_in else display_name}</div>
      </div>
    </div>
  </aside>

  <!-- ── Main ────────────────────────────────────────────────────────── -->
  <div id="main">
    <div id="topbar">
      <button class="tb-ham" onclick="toggleSidebar()" title="Toggle sidebar">☰</button>
      <span id="tb-title"></span>
      <span class="tb-badge" id="tb-msgcount" style="display:none">0 msgs</span>
      <button class="tb-setup" onclick="openSetupDB()">{'🔌 Connect to Odoo' if not is_logged_in else '+ New Project'}</button>
    </div>

    <div id="messages">
      <div id="welcome">
        {_welcome_html}
      </div>
    </div>

    <div class="attach-bar">
      <label class="attach-label" for="fileInput">📎 Attach</label>
      <input type="file" id="fileInput" accept=".csv,.xlsx,.xls,image/*" onchange="attachFile(this)" onclick="this.value=null">
      <span id="fileBadge"></span>
    </div>

    <div id="input-area">
      <div class="input-wrap">
        <textarea id="input" rows="1" placeholder="{_input_placeholder}" {_input_disabled}></textarea>
        <button id="send" onclick="sendMessage()" title="Send (Enter)" {_input_disabled}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <line x1="22" y1="2" x2="11" y2="13"></line>
            <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
          </svg>
        </button>
        <button id="stop" onclick="stopMessage()" title="Stop" disabled>
          <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor" stroke="none"><circle cx="12" cy="12" r="10"/></svg>
        </button>
        { '<button id="dbg-send" onclick="sendMessage()" title="Debug send" style="margin-left:8px;padding:.4rem .55rem;border-radius:6px;border:1px solid #e5e7eb;background:#fff;color:#333;font-size:.82rem">DBG</button>' if _debug_enabled() else '' }
      </div>
      <div class="input-hint">{_input_hint}</div>
    </div>
  </div>

<script>
  let sessionId    = null;
  let sessionList  = [];   // {{id, title, msgCount}}
  let attachedFile  = null;
  let attachedImage = null;
  let currentFetchController = null;

  // ── File attach ────────────────────────────────────────────────────────────
  async function attachFile(input) {{
    const file = input.files[0];
    if (!file) return;
    const badge = document.getElementById('fileBadge');

    // ── Image ──────────────────────────────────────────────────────────────
    if (file.type.startsWith('image/')) {{
      badge.innerHTML = '<span class="file-badge">⏳ Loading ' + file.name + '…</span>';
      try {{
        const b64    = await toBase64(file);
        const dataUrl = 'data:' + file.type + ';base64,' + b64;
        attachedImage = {{name: file.name, mime: file.type, b64, dataUrl}};
        attachedFile  = null;
        badge.innerHTML = '<img class="img-preview" src="' + dataUrl + '">'
          + '<span class="file-badge">🖼️ ' + file.name + '</span>'
          + ' <a href="#" onclick="clearFile();return false;" style="color:#f85149;font-size:.75rem">✕</a>';
        document.getElementById('input').placeholder = 'Send to read bill data — or type "create vendor bill in Odoo" to save it…';
      }} catch(e) {{
        badge.innerHTML = '<span class="file-badge" style="background:#3d1a1a;color:#f85149">⚠️ ' + e.message + '</span>';
      }}
      return;
    }}

    // ── CSV / Excel ────────────────────────────────────────────────────────
    badge.innerHTML = '<span class="file-badge">⏳ Parsing ' + file.name + '…</span>';
    try {{
      const b64 = await toBase64(file);
      const res = await fetch('/file/parse', {{
        method: 'POST',
        credentials: 'include',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{file_b64: b64, file_name: file.name, file_mime: file.type}})
      }});
      if (!res.ok && res.status === 401) {{
        badge.innerHTML = '<span class="file-badge" style="background:#3d1a1a;color:#f85149">⚠️ Session expired — please refresh the page and log in again.</span>';
        return;
      }}
      const data = await res.json();
      if (data.error) {{
        badge.innerHTML = '<span class="file-badge" style="background:#3d1a1a;color:#f85149">⚠️ ' + data.error + '</span>';
        return;
      }}
      attachedFile  = data;
      attachedImage = null;
      badge.innerHTML = '<span class="file-badge">📄 ' + file.name + ' (' + data.total + ' rows, ' + data.headers.length + ' cols)</span>'
        + ' <a href="#" onclick="clearFile();return false;" style="color:#f85149;font-size:.75rem">✕</a>';
      document.getElementById('input').placeholder = 'Describe what to do with this file (e.g. import as products, update partners…)';
    }} catch(e) {{
      badge.innerHTML = '<span class="file-badge" style="background:#3d1a1a;color:#f85149">⚠️ ' + e.message + '</span>';
    }}
  }}

  function clearFile() {{
    attachedFile  = null;
    attachedImage = null;
    document.getElementById('fileBadge').innerHTML = '';
    document.getElementById('fileInput').value = '';
    document.getElementById('input').placeholder = 'Ask anything, attach a bill image or CSV/Excel file…';
  }}

  function toBase64(file) {{
    return new Promise((resolve, reject) => {{
      const reader = new FileReader();
      reader.onload  = () => resolve(reader.result.split(',')[1]);
      reader.onerror = reject;
      reader.readAsDataURL(file);
    }});
  }}

  // ── Sidebar history ────────────────────────────────────────────────────────
  function addToHistory(id, title, msgCount) {{
    const existing = sessionList.findIndex(s => s.id === id);
    if (existing >= 0) {{
      sessionList[existing].title    = title;
      sessionList[existing].msgCount = msgCount;
    }} else {{
      sessionList.unshift({{id, title, msgCount}});
    }}
    renderHistory();
    setActiveHistoryItem(id);
    // Persist to server
    fetch('/sessions/record', {{


      method: 'POST',
      headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{session_id: id, title, msg_count: msgCount}})

      
    }}).catch(() => {{}});
  }}

  async function loadSessionHistory() {{
    try {{
      const res  = await fetch('/sessions/history');
      if (!res.ok) return;
      const data = await res.json();
      const sessions = data.sessions || [];
      sessionList = sessions;
      renderHistory();
    }} catch(e) {{}}
  }}

  function renderHistory() {{
    const el = document.getElementById('sb-history');
    el.innerHTML = '';
    sessionList.forEach(s => {{
      const item = document.createElement('div');
      item.className = 'sb-item' + (s.id === sessionId ? ' active' : '');
      item.dataset.id = s.id;

      const icon = document.createElement('span');
      icon.className = 'sb-item-icon';
      icon.textContent = '💬';

      const name = document.createElement('span');
      name.className = 'sb-item-name';
      name.textContent = s.title || s.id;

      const del = document.createElement('span');
      del.className = 'sb-item-del';
      del.textContent = '✕';
      del.title = 'Delete';
      del.onclick = (e) => {{ e.stopPropagation(); deleteHistoryItem(s.id); }};

      item.appendChild(icon);
      item.appendChild(name);
      item.appendChild(del);
      item.onclick = () => switchSession(s.id);
      el.appendChild(item);
    }});
  }}

  async function deleteHistoryItem(id) {{
    await fetch('/sessions/history/' + id, {{method: 'DELETE'}}).catch(() => {{}});
    sessionList = sessionList.filter(s => s.id !== id);
    renderHistory();
    if (sessionId === id) newSession();
  }}

  function setActiveHistoryItem(id) {{
    document.querySelectorAll('.sb-item').forEach(el => {{
      el.classList.toggle('active', el.dataset.id === String(id));
    }});
  }}

  async function switchSession(id) {{
    const s = sessionList.find(x => x.id === id);
    if (!s) return;
    sessionId = id;
    msgCount  = s.msgCount || 0;
    document.getElementById('tb-title').textContent = s.title || id;
    updateMsgCount(msgCount);
    setActiveHistoryItem(id);

    const msgs = document.getElementById('messages');
    msgs.innerHTML = '<div style="text-align:center;color:#9ca3af;padding:3rem;font-size:.82rem">Loading…</div>';

    try {{
      const res  = await fetch('/chat/session/' + id);
      const data = await res.json();
      msgs.innerHTML = '';

      if (!data.found || !data.messages || data.messages.length === 0) {{
        // Session expired (server restarted) — show notice
        const notice = document.createElement('div');
        notice.style.cssText = 'text-align:center;color:#9ca3af;padding:3rem;font-size:.82rem;line-height:1.6';
        notice.innerHTML = '💬 <strong>' + escHtml(s.title) + '</strong><br>Messages are no longer available (server was restarted).<br>You can continue this topic by typing below.';
        msgs.appendChild(notice);
      }} else {{
        data.messages.forEach(m => {{
          if (m.role === 'user' || m.role === 'assistant') {{
            let content = typeof m.content === 'string' ? m.content : JSON.stringify(m.content);
            if (m.role === 'user') content = stripRagPrefix(content);
            appendMessage(m.role, content, '', [], []);
          }}
        }});
      }}
    }} catch(e) {{
      msgs.innerHTML = '';
    }}
  }}

  function escHtml(t) {{
    return t.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  }}

  function toggleSidebar() {{
    document.getElementById('sidebar').classList.toggle('collapsed');
  }}

  function updateMsgCount(n) {{
    const el = document.getElementById('tb-msgcount');
    el.textContent = n + ' msg' + (n !== 1 ? 's' : '');
    el.style.display = n ? '' : 'none';
  }}

  function useChip(text) {{
    document.getElementById('input').value = text;
    sendMessage();
  }}

  // ── Send message ───────────────────────────────────────────────────────────
  let msgCount = 0;

  async function sendMessage() {{
    const input = document.getElementById('input');
    console.log('[DEBUG] sendMessage invoked, inputEl=', input);
    let msg   = input ? input.value.trim() : '';
    if (!msg && !attachedImage && !attachedFile) return;
    if (!msg && attachedImage) msg = 'Read this bill and send me the data';
    if (!msg && attachedFile)  msg = 'Import this file into Odoo';

    input.value = '';
    input.style.height = 'auto';

    // Hide welcome on first message
    const welcome = document.getElementById('welcome');
    if (welcome) welcome.remove();

    let userDisplay  = msg;
    let userImageUrl = null;
    let payload      = {{message: msg, session_id: sessionId}};

    if (attachedImage) {{
      userImageUrl = attachedImage.dataUrl;
      payload.image_b64  = attachedImage.b64;
      payload.image_mime = attachedImage.mime;
      payload.image_name = attachedImage.name;
      if (!payload.message || payload.message === msg) {{
        payload.message = msg + '\\n\\n[Bill image attached]';
      }}
      clearFile();
    }} else if (attachedFile) {{
      const fc = attachedFile;
      userDisplay = msg + '\\n📄 ' + fc.filename + ' (' + fc.total + ' rows, ' + fc.headers.length + ' cols)';
      payload.file_id = fc.file_id;
      const msgLower = msg.toLowerCase();
      const readKw   = ['read','show','display','send me','what is in',"what's in",'check','preview','view','print','tell me','give me'];
      const createKw = ['import','create','add ','save','insert','upload to','banavo','create karo'];
      const wantsRead   = readKw.some(k => msgLower.includes(k));
      const wantsCreate = createKw.some(k => msgLower.includes(k));
      const readOnly = wantsRead && !wantsCreate;
      payload.read_only_file = readOnly;
      payload.message = msg + '\\n\\n'
        + '[Excel file attached: **' + fc.filename + '**]\\n'
        + 'Rows: ' + fc.total + ' | Columns (' + fc.headers.length + '): ' + fc.headers.join(', ') + '\\n'
        + 'file_id: ' + fc.file_id + '\\n\\n'
        + (readOnly
            ? 'READ ONLY — call excel_query with file_id="' + fc.file_id + '" and display the data as a table. DO NOT create any Odoo records.'
            : 'Call excel_query with file_id="' + fc.file_id + '" to read ALL rows, then import/create the records in Odoo as requested.');
      clearFile();
    }}

    msgCount++;
    appendMessage('user', stripRagPrefix(userDisplay), '', [], [], userImageUrl);
    const typing = appendTyping();
    document.getElementById('send').disabled = true;

    try {{
      // Create an AbortController so the request can be cancelled
      try {{ if (currentFetchController) {{ currentFetchController = null; }} }} catch(e){{}}
      const controller = new AbortController();
      currentFetchController = controller;
      // show stop button, hide send while request is inflight
      const sendBtn = document.getElementById('send');
      const stopBtn = document.getElementById('stop');
      if (sendBtn) sendBtn.style.display = 'none';
      if (stopBtn) {{ stopBtn.style.display = 'flex'; stopBtn.disabled = false; }}

      payload.display_message = userDisplay;
      const res  = await fetch('/chat/session', {{
        method:  'POST',
        headers: {{'Content-Type': 'application/json'}},
        body:    JSON.stringify(payload),
        signal:  controller.signal
      }});
      const data = await res.json();
      typing.remove();

      if (data.error && !data.content) {{
        appendMessage('error', '⚠️ ' + data.error, '', [], []);
      }} else {{
        sessionId = data.session_id;
        msgCount++;
        const title     = msg.slice(0, 40) + (msg.length > 40 ? '…' : '');
        const content   = data.content  || '';
        const openLinks = data.open_records || [];
        const exports   = data.exports  || [];
        const excelTable = data.excel_table || null;
        const toolsUsed = (data.tool_calls_made || []).map(t => t.tool).join(', ');
        const extra     = toolsUsed ? '🔧 ' + toolsUsed : '';
        appendMessage('assistant', content, extra, openLinks, exports, null, excelTable);

        document.getElementById('tb-title').textContent = title;
        updateMsgCount(msgCount);
        addToHistory(sessionId, title, msgCount);
      }}
    }} catch(e) {{
      typing.remove();
      if (e.name === 'AbortError') {{
        appendMessage('error', '⚠️ Message sending stopped by user.', '', [], []);
      }} else {{
        appendMessage('error', '⚠️ Network error: ' + e.message, '', [], []);
      }}
    }} finally {{
      // Cleanup controller and buttons
      try {{ if (currentFetchController) {{ currentFetchController = null; }} }} catch(e){{}}
      const stopBtn = document.getElementById('stop');
      const sendBtn = document.getElementById('send');
      if (stopBtn) {{ stopBtn.disabled = true; stopBtn.style.display = 'none'; }}
      if (sendBtn) {{ sendBtn.disabled = false; sendBtn.style.display = 'flex'; }}
      input.focus();
    }}
  }}

  // ── Strip RAG knowledge_base prefix from user messages ───────────────────
  function stripRagPrefix(text) {{
    if (!text) return text;
    return text.replace(/^<knowledge_base>[\s\S]*?<\/knowledge_base>\s*Use the knowledge above if relevant to answer:\s*/i, '').trim();
  }}

  // ── Stop an inflight send request ─────────────────────────────────────
  function stopMessage() {{
    try {{
      if (currentFetchController) {{
        currentFetchController.abort();
        currentFetchController = null;
      }}
      const stopBtn = document.getElementById('stop');
      const sendBtn = document.getElementById('send');
      if (stopBtn) {{ stopBtn.disabled = true; stopBtn.style.display = 'none'; }}
      if (sendBtn) {{ sendBtn.disabled = false; sendBtn.style.display = 'flex'; }}
    }} catch(e) {{ /* ignore */ }}
  }}

  // ── Strip raw tool-call text DeepSeek occasionally emits ─────────────────
  function stripToolCalls(text) {{
    if (!text) return '';
    text = text.replace(/<function=\w+>[\s\S]*?<\/function>/g, '');
    text = text.replace(/```(?:python|tool_call)[^`]*```/gs, '');
    text = text.replace(/```(?:json)?[^`]*```/gs, '');
    return text.trim();
  }}

  // ── Simple markdown renderer ───────────────────────────────────────────────
  function renderMarkdown(text) {{
    if (!text) return '';
    // Safer renderer with fenced code block language capture.
    return text
      .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
      .replace(/```(\\w+)?\\n([\\s\\S]*?)```/g, function(_, lang, code) {{
        const language = (lang || '').toLowerCase();
        const langLabel = language ? '<div class="lang-label">' + language + '</div>' : '';
        const codeEsc = code.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
        const cls = language ? 'language-' + language : '';
        return '<pre class="code-block">' + langLabel + '<code class="' + cls + '">' + codeEsc + '</code></pre>';
      }})
      .replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>')
      .replace(/\*(.+?)\*/g,'<em>$1</em>')
      .replace(/`([^`]+)`/g,'<code class="inline">$1</code>')
      .replace(/\\n/g,'<br>');
  }}

  // ── Render message ─────────────────────────────────────────────────────────
  function appendMessage(role, text, extra, openLinks, exports, imageUrl, excelTable) {{
    const row = document.createElement('div');
    row.className = 'msg-row ' + (role === 'user' ? 'user' : role === 'error' ? 'error' : 'assistant');

    const av = document.createElement('div');
    av.className = 'msg-av ' + (role === 'user' ? 'user-av' : 'ai-av');
    av.textContent = role === 'user' ? '{initials}' : 'AI';

    const body   = document.createElement('div');
    body.className = 'msg-body';

    const bubble = document.createElement('div');
    bubble.className = 'msg-bubble';

    if (role === 'assistant') {{
      bubble.innerHTML = renderMarkdown(stripToolCalls(text || ''));
    }} else if (role === 'error') {{
      bubble.innerHTML = renderMarkdown(text || '');
    }} else {{
      (text || '').split('\\n').forEach((line, i) => {{
        if (i > 0) bubble.appendChild(document.createElement('br'));
        bubble.appendChild(document.createTextNode(line));
      }});
    }}

    // Run syntax highlighting if highlight.js is available
    try {{
      if (window.hljs) {{
        bubble.querySelectorAll('pre code').forEach((block) => {{
          try {{ hljs.highlightElement(block); }} catch(e) {{ /* ignore */ }}
        }});
      }}
    }} catch(e) {{ /* ignore */ }}

    if (imageUrl) {{
      const img = document.createElement('img');
      img.className = 'user-img';
      img.src = imageUrl;
      bubble.appendChild(img);
    }}

    (openLinks || []).forEach(link => {{
      const btn = document.createElement('a');
      btn.className = 'open-btn';
      btn.href      = link.url;
      btn.target    = '_blank';
      btn.rel       = 'noopener noreferrer';
      btn.textContent = '🔗 ' + (link.label || 'Open in Odoo');
      bubble.appendChild(document.createElement('br'));
      bubble.appendChild(btn);
    }});

    (exports || []).forEach(exp => {{
      const btn = document.createElement('a');
      btn.className = 'dl-btn';
      btn.textContent = '⬇️ Download ' + exp.filename + ' (' + exp.record_count + ' rows)';
      btn.href = 'data:application/' + (exp.format === 'xlsx'
        ? 'vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        : 'octet-stream') + ';base64,' + exp.content_b64;
      btn.download = exp.filename;
      bubble.appendChild(document.createElement('br'));
      bubble.appendChild(btn);
    }});

    if (excelTable && Array.isArray(excelTable)) {{
      excelTable.forEach(table => {{
        const wrapper = document.createElement('div');
        wrapper.className = 'data-table-wrapper';
        const tbl = document.createElement('table');
        tbl.className = 'data-table';
        const thead = document.createElement('thead');
        const headRow = document.createElement('tr');
        (table.headers || []).forEach(h => {{
          const th = document.createElement('th');
          th.textContent = h;
          headRow.appendChild(th);
        }});
        thead.appendChild(headRow);
        tbl.appendChild(thead);

        const tbody = document.createElement('tbody');
        (table.rows || []).forEach(row => {{
          const tr = document.createElement('tr');
          const cells = Array.isArray(row) ? row.slice() : [row];
          while (cells.length < (table.headers || []).length) cells.push('');
          cells.forEach(cell => {{
            const td = document.createElement('td');
            td.textContent = cell == null ? '' : cell;
            tr.appendChild(td);
          }});
          tbody.appendChild(tr);
        }});
        tbl.appendChild(tbody);

        wrapper.appendChild(tbl);
        bubble.appendChild(document.createElement('br'));
        bubble.appendChild(wrapper);
      }});
    }}

    body.appendChild(bubble);

    if (extra) {{
      const info = document.createElement('div');
      info.className = 'tool-info';
      info.textContent = extra;
      body.appendChild(info);
    }}

    row.appendChild(av);
    row.appendChild(body);

    document.getElementById('messages').appendChild(row);
    row.scrollIntoView({{behavior: 'smooth'}});
    return row;
  }}

  function appendTyping() {{
    const row = document.createElement('div');
    row.className = 'msg-row assistant';
    const av = document.createElement('div');
    av.className = 'msg-av ai-av';
    av.textContent = 'AI';
    const body = document.createElement('div');
    body.className = 'msg-body';
    const bubble = document.createElement('div');
    bubble.className = 'typing-bubble';
    bubble.innerHTML = '<span class="dot"></span><span class="dot"></span><span class="dot"></span>';
    body.appendChild(bubble);
    row.appendChild(av);
    row.appendChild(body);
    document.getElementById('messages').appendChild(row);
    row.scrollIntoView({{behavior: 'smooth'}});
    return row;
  }}

  function newSession() {{
    sessionId = null;
    msgCount  = 0;
    clearFile();
    document.getElementById('tb-title').textContent = '';
    updateMsgCount(0);
    setActiveHistoryItem(null);
    const msgs = document.getElementById('messages');
    msgs.innerHTML = '';
    const welcome = document.createElement('div');
    welcome.id = 'welcome';
    welcome.innerHTML = `
      <div class="wlc-icon"><img src="/logo.gif" alt="Cognitive AI"></div>
      <h2>Your Odoo Assistant, Ask Queries ?</h2>
      <p>Start a conversation by typing a message below</p>
      <p style="margin-top:.4rem">I can help you to explore Odoo Modules, Reports and your daily tasks.</p>
      `;
    msgs.appendChild(welcome);
  }}

  (function() {{
    function setupInputListeners() {{
      const inputEl = document.getElementById('input');
      if (!inputEl) {{ console.warn('[DEBUG] input element not found when attaching listeners'); return; }}
      inputEl.addEventListener('keydown', e => {{ if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); sendMessage(); }} }});
      inputEl.addEventListener('input', function() {{ this.style.height = 'auto'; this.style.height = Math.min(this.scrollHeight, 140) + 'px'; }});
      console.log('[DEBUG] input listeners attached');
    }}
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', setupInputListeners);
    else setupInputListeners();
  }})();

  // ── Config modal ───────────────────────────────────────────────────────────
  // ── DB Config modal ───────────────────────────────────────────────────────
  function openDbConfig() {{
    document.getElementById('dbConfigOverlay').classList.add('open');
    document.getElementById('dbCfgMsg').innerHTML = '';
    fetch('/admin/config')
      .then(r => r.json())
      .then(d => {{
        document.getElementById('dbUrl').value  = d.ODOO_URL      || '';
        document.getElementById('dbName').value = d.ODOO_DB       || '';
        document.getElementById('dbUser').value = d.ODOO_USER     || '';
        document.getElementById('dbPass').value = d.ODOO_PASSWORD || '';
      }})
      .catch(e => showDbCfgMsg('err', 'Failed to load config: ' + e.message));
  }}

  function closeDbConfig() {{
    document.getElementById('dbConfigOverlay').classList.remove('open');
  }}

  async function saveDbConfig() {{
    const btn = document.getElementById('dbCfgSaveBtn');
    btn.disabled = true; btn.textContent = 'Saving…';
    const payload = {{
      ODOO_URL:      document.getElementById('dbUrl').value.trim(),
      ODOO_DB:       document.getElementById('dbName').value.trim(),
      ODOO_USER:     document.getElementById('dbUser').value.trim(),
      ODOO_PASSWORD: document.getElementById('dbPass').value,
    }};
    try {{
      const res  = await fetch('/admin/config/save', {{
        method: 'POST', headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify(payload),
      }});
      const data = await res.json();
      if (data.error) showDbCfgMsg('err', '⚠ ' + data.error);
      else {{ showDbCfgMsg('ok', '✓ DB config saved — no restart needed.'); }}
    }} catch(e) {{
      showDbCfgMsg('err', '⚠ Network error: ' + e.message);
    }} finally {{
      btn.disabled = false; btn.textContent = 'Save & Apply';
    }}
  }}

  function showDbCfgMsg(type, text) {{
    const el = document.getElementById('dbCfgMsg');
    el.innerHTML = '<div class="cfg-' + type + '">' + text + '</div>';
    if (type === 'ok') setTimeout(() => {{ el.innerHTML = ''; closeDbConfig(); }}, 2000);
  }}

  // ── GitHub Config modal ────────────────────────────────────────────────────
  function openGithubConfig() {{
    document.getElementById('githubConfigOverlay').classList.add('open');
    document.getElementById('ghCfgMsg').innerHTML = '';
    fetch('/setup/github')
      .then(r => r.json())
      .then(d => {{
        document.getElementById('ghToken').value   = d.GITHUB_TOKEN   || '';
        document.getElementById('ghRepo').value    = d.GITHUB_REPO    || '';
        document.getElementById('ghBranch').value  = d.GITHUB_BRANCH  || '';
        document.getElementById('ghGitName').value = d.GIT_USER_NAME  || '';
        document.getElementById('ghGitEmail').value= d.GIT_USER_EMAIL || '';
      }})
      .catch(e => showGhCfgMsg('err', 'Failed to load config: ' + e.message));
  }}

  function closeGithubConfig() {{
    document.getElementById('githubConfigOverlay').classList.remove('open');
  }}

  async function saveGithubConfig() {{
    const btn = document.getElementById('ghCfgSaveBtn');
    btn.disabled = true; btn.textContent = 'Saving…';
    const payload = {{
      GITHUB_TOKEN:   document.getElementById('ghToken').value,
      GITHUB_REPO:    document.getElementById('ghRepo').value.trim(),
      GITHUB_BRANCH:  document.getElementById('ghBranch').value.trim(),
      GIT_USER_NAME:  document.getElementById('ghGitName').value.trim(),
      GIT_USER_EMAIL: document.getElementById('ghGitEmail').value.trim(),
    }};
    try {{
      const res  = await fetch('/setup/github', {{
        method: 'POST', headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify(payload),
      }});
      const data = await res.json();
      if (data.error) showGhCfgMsg('err', '⚠ ' + data.error);
      else {{
        showGhCfgMsg('ok', '✓ GitHub config saved.');
        loadGithubStatus();
      }}
    }} catch(e) {{
      showGhCfgMsg('err', '⚠ Network error: ' + e.message);
    }} finally {{
      btn.disabled = false; btn.textContent = 'Save & Apply';
    }}
  }}

  function showGhCfgMsg(type, text) {{
    const el = document.getElementById('ghCfgMsg');
    el.innerHTML = '<div class="cfg-' + type + '">' + text + '</div>';
    if (type === 'ok') setTimeout(() => {{ el.innerHTML = ''; closeGithubConfig(); }}, 2000);
  }}

  document.addEventListener('keydown', e => {{ if (e.key === 'Escape') {{ closeDbConfig(); closeGithubConfig(); closeSetupDB(); }} }});

  // Auto-open New Project modal when not connected
  const _isLoggedIn = {'false' if not is_logged_in else 'true'};
  if (!_isLoggedIn) {{
    window.addEventListener('DOMContentLoaded', () => openSetupDB());
  }}

  // ── Project switcher ───────────────────────────────────────────────────────
  let _projList = [];
  let _currentProjectName = '{active_proj_name}';

  async function loadProjects() {{
    try {{
      const res = await fetch('/projects');
      if (!res.ok) return;
      const data = await res.json();
      _projList = data.projects || [];
      renderProjDD();
      const active = _projList.find(p => p.active);
      if (active) {{
        document.getElementById('projBtnName').textContent = active.name;
        _currentProjectName = active.name;
      }}
    }} catch(e) {{}}
  }}

  function renderProjDD() {{
    const dd = document.getElementById('projDD');
    if (!dd) return;
    let html = '';
    _projList.forEach(p => {{
      const isActive = p.active;
      html += `<div class="proj-dd-item${{isActive ? ' active' : ''}}" onclick="switchProj('${{escHtml(p.name)}}')">
        <span style="font-size:.7rem">${{isActive ? '✓' : ''}}</span>
        <span class="proj-dd-item-name">${{escHtml(p.name)}}</span>
        <span class="proj-dd-item-name" style="color:#9ca3af;font-size:.7rem;font-weight:400">${{escHtml(p.odoo_db || '')}}</span>
        ${{!isActive ? `<span class="proj-dd-del" onclick="event.stopPropagation();deleteProj('${{escHtml(p.name)}}')" title="Remove">✕</span>` : ''}}
      </div>`;
    }});
    html += `<div class="proj-dd-add" onclick="closeProjDD();openSetupDB()">＋ Add New Project</div>`;
    dd.innerHTML = html;
  }}

  function toggleProjDD() {{
    const dd = document.getElementById('projDD');
    const ch = document.getElementById('projChevron');
    dd.classList.toggle('open');
    ch.classList.toggle('open');
    if (dd.classList.contains('open')) renderProjDD();
  }}

  function closeProjDD() {{
    document.getElementById('projDD').classList.remove('open');
    document.getElementById('projChevron').classList.remove('open');
  }}

  async function switchProj(name) {{
    closeProjDD();
    try {{
      const res = await fetch('/projects/switch', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{name}})
      }});
      const data = await res.json();
      if (data.ok) window.location.reload();
      else alert('Failed to switch: ' + (data.error || 'Unknown error'));
    }} catch(e) {{ alert('Network error: ' + e.message); }}
  }}

  async function deleteProj(name) {{
    if (!confirm(`Remove project "${{name}}"?`)) return;
    try {{
      await fetch('/projects/delete', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{name}})
      }});
      await loadProjects();
    }} catch(e) {{}}
  }}

  // Close dropdown on outside click
  document.addEventListener('click', e => {{
    const wrap = document.getElementById('projWrap');
    if (wrap && !wrap.contains(e.target)) closeProjDD();
  }});

  if (_isLoggedIn) {{ loadProjects(); loadSessionHistory(); loadGithubStatus(); }}

  async function loadGithubStatus() {{
    const bar   = document.getElementById('gh-status-bar');
    const dot   = document.getElementById('gh-dot');
    const label = document.getElementById('gh-label');
    if (!dot || !label || !bar) return;
    try {{
      const res  = await fetch('/github/status');
      if (!res.ok) {{ throw new Error('HTTP ' + res.status); }}
      const d = await res.json();
      if (d.connected && d.reachable) {{
        bar.style.display = 'flex';
        dot.className     = 'gh-dot gh-dot-ok';
        label.textContent = '⎔ ' + (d.repo || 'GitHub') + ' (' + (d.branch || 'main') + ')';
        bar.title         = 'Connected to ' + d.repo + ' @ ' + d.branch;
        loadGithubModules();
      }} else if (d.connected && !d.reachable) {{
        bar.style.display = 'flex';
        dot.className     = 'gh-dot gh-dot-warn';
        label.textContent = '⎔ ' + (d.repo || 'GitHub') + ' (unreachable)';
        bar.title         = 'Token and repo set but GitHub could not be reached.';
        hideRPanel();
      }} else {{
        bar.style.display = 'none';
        hideRPanel();
      }}
    }} catch(e) {{
      bar.style.display = 'none';
      hideRPanel();
    }}
  }}

  let _allModules = [];

  function hideRPanel() {{
    const rp = document.getElementById('rpanel');
    if (rp) rp.classList.remove('visible');
  }}

  async function loadGithubModules() {{
    const rp    = document.getElementById('rpanel');
    const list  = document.getElementById('rp-list');
    const badge = document.getElementById('rp-repo-badge');
    const brBadge = document.getElementById('rp-branch-badge');
    const count = document.getElementById('rp-count');
    if (!rp || !list) return;

    rp.classList.add('visible');
    list.innerHTML = '<div class="rp-loading">⏳ Loading modules…</div>';

    try {{
      const res  = await fetch('/github/modules');
      const data = await res.json();
      _allModules = data.modules || [];

      if (badge)   badge.textContent   = data.repo   || '';
      if (brBadge) brBadge.textContent = data.branch || 'main';
      if (count)   count.textContent   = _allModules.length ? _allModules.length + ' modules' : '';

      renderModules(_allModules);
    }} catch(e) {{
      list.innerHTML = '<div class="rp-empty">Failed to load modules.</div>';
    }}
  }}

  function renderModules(modules) {{
    const list = document.getElementById('rp-list');
    if (!list) return;
    if (!modules.length) {{
      list.innerHTML = '<div class="rp-empty">No Odoo modules found in this repo.</div>';
      return;
    }}
    list.innerHTML = modules.map(m =>
      `<div class="rp-mod" onclick="insertModuleName('${{m}}')" title="${{m}}">
        <span class="rp-mod-icon">📦</span>
        <span class="rp-mod-name">${{m}}</span>
       </div>`
    ).join('');
  }}

  function filterModules(q) {{
    const filtered = q ? _allModules.filter(m => m.toLowerCase().includes(q.toLowerCase())) : _allModules;
    const count = document.getElementById('rp-count');
    if (count) count.textContent = filtered.length + ' modules';
    renderModules(filtered);
  }}

  function insertModuleName(name) {{
    const inp = document.getElementById('input');
    if (!inp) return;
    const cur = inp.value;
    inp.value = cur ? cur + ' ' + name : name;
    inp.focus();
  }}

  // ── New Project Modal ─────────────────────────────────────────────────────────
  function openSetupDB() {{
    document.getElementById('setupOverlay').classList.add('open');
    setMsgSDB('setupMsg1', '', '');
    setMsgSDB('setupMsg2', '', '');
    setMsgSDB('setupMsg3', '', '');
    document.getElementById('sProjName').value = '';
    showSetupStep(1);
  }}

  function closeSetupDB() {{
    document.getElementById('setupOverlay').classList.remove('open');
  }}

  function showSetupStep(n) {{
    document.getElementById('setupStep1').classList.toggle('active', n === 1);
    document.getElementById('setupStep2').classList.toggle('active', n === 2);
    document.getElementById('setupStep3').classList.toggle('active', n === 3);
  }}

  function setMsgSDB(id, type, text) {{
    const el = document.getElementById(id);
    el.className = 'sdb-msg' + (type ? ' ' + type : '');
    el.textContent = text;
  }}

  async function testSetupConnection() {{
    const url = document.getElementById('sUrl').value.trim().replace(/\/+$/, '');
    const db  = document.getElementById('sDb').value.trim();
    const btn = document.getElementById('setupTestBtn');
    setMsgSDB('setupMsg1', '', '');
    if (!url || !db) {{ setMsgSDB('setupMsg1', 'err', 'Both fields are required.'); return; }}
    btn.disabled = true; btn.textContent = 'Testing…';
    try {{
      const res  = await fetch('/connect/test', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{url, db}})
      }});
      const data = await res.json();
      if (data.ok) {{
        document.getElementById('sLoginUrl').value = url;
        document.getElementById('sLoginDb').value  = db;
        document.getElementById('setupStep2Sub').textContent =
          'Connected to ' + data.db + (data.server_version ? ' (v' + data.server_version + ')' : '') + '. Enter your credentials.';
        document.getElementById('sEmail').value    = '';
        document.getElementById('sPassword').value = '';
        setMsgSDB('setupMsg2', '', '');
        showSetupStep(2);
        setTimeout(() => document.getElementById('sEmail').focus(), 80);
      }} else {{
        setMsgSDB('setupMsg1', 'err', '⚠ ' + (data.error || 'Connection failed'));
      }}
    }} catch(e) {{
      setMsgSDB('setupMsg1', 'err', '⚠ Network error: ' + e.message);
    }} finally {{
      btn.disabled = false; btn.textContent = 'Test Connection →';
    }}
  }}

  async function submitSetupLogin() {{
    const url      = document.getElementById('sLoginUrl').value;
    const db       = document.getElementById('sLoginDb').value;
    const email    = document.getElementById('sEmail').value.trim();
    const password = document.getElementById('sPassword').value;
    const btn      = document.getElementById('setupLoginBtn');
    setMsgSDB('setupMsg2', '', '');
    if (!email || !password) {{ setMsgSDB('setupMsg2', 'err', 'Enter your email and password.'); return; }}
    btn.disabled = true; btn.textContent = 'Signing in…';
    try {{
      const res  = await fetch('/connect/login', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{url, db, email, password}})
      }});
      const data = await res.json();
      if (data.ok) {{
        setMsgSDB('setupMsg2', 'ok', '✓ Signed in successfully!');
        const projName = document.getElementById('sProjName').value.trim() || db;
        await fetch('/projects/save', {{
          method: 'POST',
          headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{name: projName}})
        }});
        setTimeout(() => {{
          setMsgSDB('setupMsg3', '', '');
          document.getElementById('sAddonsPath').value = '';
          document.getElementById('sGhToken').value = '';
          document.getElementById('sGhRepo').value = '';
          document.getElementById('sGhBranch').value = '';
          document.getElementById('sGitName').value = '';
          document.getElementById('sGitEmail').value = '';
          showSetupStep(3);
          setTimeout(() => document.getElementById('sAddonsPath').focus(), 80);
        }}, 600);
      }} else {{
        setMsgSDB('setupMsg2', 'err', '⚠ ' + (data.error || 'Login failed'));
        btn.disabled = false; btn.textContent = 'Sign In →';
      }}
    }} catch(e) {{
      setMsgSDB('setupMsg2', 'err', '⚠ Network error: ' + e.message);
      btn.disabled = false; btn.textContent = 'Sign In →';
    }}
  }}

  async function saveGithubSetup() {{
    const addonsPath = document.getElementById('sAddonsPath').value.trim();
    const token  = document.getElementById('sGhToken').value.trim();
    const repo   = document.getElementById('sGhRepo').value.trim();
    const branch = document.getElementById('sGhBranch').value.trim();
    const name   = document.getElementById('sGitName').value.trim();
    const email  = document.getElementById('sGitEmail').value.trim();
    const btn    = document.getElementById('setupGhBtn');
    setMsgSDB('setupMsg3', '', '');
    if (!token && !repo && !name && !email && !addonsPath) {{ skipGithubSetup(); return; }}
    if (repo && !repo.includes('/')) {{
      setMsgSDB('setupMsg3', 'err', '⚠ Repository must be in format: owner/repo-name');
      return;
    }}
    btn.disabled = true; btn.textContent = 'Saving…';
    // Save addons path to the active project
    if (addonsPath) {{
      await fetch('/projects/save', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{name: _currentProjectName || 'default', odoo_addons_path: addonsPath}})
      }}).catch(() => {{}});
    }}
    try {{
      const res  = await fetch('/setup/github', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{
          GITHUB_TOKEN:   token  || undefined,
          GITHUB_REPO:    repo   || undefined,
          GITHUB_BRANCH:  branch || undefined,
          GIT_USER_NAME:  name   || undefined,
          GIT_USER_EMAIL: email  || undefined,
        }})
      }});
      const data = await res.json();
      if (data.error) {{
        setMsgSDB('setupMsg3', 'err', '⚠ ' + data.error);
        btn.disabled = false; btn.textContent = 'Save & Finish';
      }} else {{
        setMsgSDB('setupMsg3', 'ok', '✓ GitHub config saved — loading…');
        setTimeout(() => window.location.reload(), 800);
      }}
    }} catch(e) {{
      setMsgSDB('setupMsg3', 'err', '⚠ Network error: ' + e.message);
      btn.disabled = false; btn.textContent = 'Save & Finish';
    }}
  }}

  function skipGithubSetup() {{
    window.location.reload();
  }}
</script>

<!-- ── Config Modal ─────────────────────────────────────────────────────── -->
<!-- ── DB Config Modal ─────────────────────────────────────────────────────── -->
<div class="cfg-overlay" id="dbConfigOverlay" onclick="if(event.target===this)closeDbConfig()">
  <div class="cfg-modal">
    <div class="cfg-hd">
      <h2>🗄 DB Configuration</h2>
      <button class="cfg-x" onclick="closeDbConfig()">✕</button>
    </div>
    <div id="dbCfgMsg"></div>
    <div class="cfg-body">
      <div class="cfg-sec">Odoo Connection</div>
      <div class="cfg-row"><label>Odoo URL</label>
        <input id="dbUrl" type="url" placeholder="https://myodoo.example.com"/></div>
      <div class="cfg-row"><label>Database Name</label>
        <input id="dbName" type="text" placeholder="mydb"/></div>
      <div class="cfg-row"><label>Username</label>
        <input id="dbUser" type="text" placeholder="admin" autocomplete="username"/></div>
      <div class="cfg-row"><label>Password</label>
        <input id="dbPass" type="password" placeholder="leave *** to keep current" autocomplete="current-password"/></div>
    </div>
    <div class="cfg-ft">
      <button class="cfg-cancel" onclick="closeDbConfig()">Cancel</button>
      <button class="cfg-save" id="dbCfgSaveBtn" onclick="saveDbConfig()">Save &amp; Apply</button>
    </div>
  </div>
</div>

<!-- ── GitHub Config Modal ─────────────────────────────────────────────────── -->
<div class="cfg-overlay" id="githubConfigOverlay" onclick="if(event.target===this)closeGithubConfig()">
  <div class="cfg-modal">
    <div class="cfg-hd">
      <h2>🐙 GitHub Configuration</h2>
      <button class="cfg-x" onclick="closeGithubConfig()">✕</button>
    </div>
    <div id="ghCfgMsg"></div>
    <div class="cfg-body">
      <div class="cfg-sec">GitHub / Git Settings</div>
      <div class="cfg-row"><label>GitHub Token <span style="color:#9ca3af;font-weight:400">(Personal Access Token)</span></label>
        <input id="ghToken" type="password" placeholder="ghp_… (leave *** to keep current)" autocomplete="off"/></div>
      <div class="cfg-row"><label>Repository <span style="color:#9ca3af;font-weight:400">(owner/repo-name)</span></label>
        <input id="ghRepo" type="text" placeholder="e.g. RishabhRajHRMS/Protein-Carb_uat"/></div>
      <div class="cfg-row"><label>Branch</label>
        <input id="ghBranch" type="text" placeholder="main"/></div>
      <div class="cfg-row"><label>Git User Name</label>
        <input id="ghGitName" type="text" placeholder="YourGitHubUsername"/></div>
      <div class="cfg-row"><label>Git Email</label>
        <input id="ghGitEmail" type="email" placeholder="you@example.com"/></div>
    </div>
    <div class="cfg-ft">
      <button class="cfg-cancel" onclick="closeGithubConfig()">Cancel</button>
      <button class="cfg-save" id="ghCfgSaveBtn" onclick="saveGithubConfig()">Save &amp; Apply</button>
    </div>
  </div>
</div>

<!-- ── New Project Modal ───────────────────────────────────────────────────── -->
<div class="sdb-overlay" id="setupOverlay" onclick="if(event.target===this)closeSetupDB()">
  <div class="sdb-modal">
    <button class="sdb-close" onclick="closeSetupDB()">✕</button>

    <!-- Step 1: URL + DB -->
    <div class="sdb-step active" id="setupStep1">
      <div class="sdb-head">
        <div class="sdb-title">Connect to Odoo</div>
        <div class="sdb-sub">Enter your Odoo server URL and database name to get started.</div>
      </div>
      <div class="sdb-body">
        <div id="setupMsg1" class="sdb-msg"></div>
        <div class="sdb-field">
          <label>Project Name <span style="color:#555;font-weight:400">(optional label)</span></label>
          <input id="sProjName" type="text" placeholder="e.g. Protein Carb UAT" autocomplete="off"/>
        </div>
        <div class="sdb-field">
          <label>Odoo URL <span style="color:#555;font-weight:400">*</span></label>
          <input id="sUrl" type="url" placeholder="https://your-odoo-instance.com" autocomplete="off"/>
        </div>
        <div class="sdb-field">
          <label>Odoo Database Name <span style="color:#555;font-weight:400">*</span></label>
          <input id="sDb" type="text" placeholder="your_database_name" autocomplete="off"/>
        </div>
        <div class="sdb-actions">
          <button class="sdb-btn-primary" id="setupTestBtn" onclick="testSetupConnection()">Test Connection →</button>
        </div>
      </div>
    </div>

    <!-- Step 2: Credentials -->
    <div class="sdb-step" id="setupStep2">
      <div class="sdb-head">
        <div class="sdb-title">Sign In</div>
        <div class="sdb-sub" id="setupStep2Sub">Enter your Odoo credentials to connect.</div>
      </div>
      <div class="sdb-body">
        <input type="hidden" id="sLoginUrl"/>
        <input type="hidden" id="sLoginDb"/>
        <div id="setupMsg2" class="sdb-msg"></div>
        <div class="sdb-field">
          <label>Odoo Username <span style="color:#555;font-weight:400">*</span></label>
          <input id="sEmail" type="email" placeholder="admin@example.com" autocomplete="username"/>
        </div>
        <div class="sdb-field">
          <label>Odoo Password <span style="color:#555;font-weight:400">*</span></label>
          <input id="sPassword" type="password" placeholder="Enter password" autocomplete="current-password"/>
        </div>
        <div class="sdb-actions">
          <button class="sdb-btn-back" onclick="showSetupStep(1)">← Back</button>
          <button class="sdb-btn-primary" id="setupLoginBtn" onclick="submitSetupLogin()">Sign In →</button>
        </div>
      </div>
    </div>

    <!-- Step 3: GitHub / Git (optional) -->
    <div class="sdb-step" id="setupStep3">
      <div class="sdb-head">
        <div class="sdb-title">🐙 GitHub / Git</div>
        <div class="sdb-sub">Optional — configure GitHub access for AI-assisted code changes.</div>
      </div>
      <div class="sdb-body">
        <div id="setupMsg3" class="sdb-msg"></div>
        <div class="sdb-field">
          <label>Addons Path <span style="color:#f59e0b;font-weight:400">★ Required for AI development</span></label>
          <input id="sAddonsPath" type="text" placeholder="/home/user/odoo/custom/MyProject" autocomplete="off"/>
        </div>
        <div class="sdb-divider"></div>
        <div class="sdb-field">
          <label>GitHub Token</label>
          <input id="sGhToken" type="password" placeholder="ghp_… personal access token" autocomplete="off"/>
        </div>
        <div class="sdb-field">
          <label>Repository <span style="color:#555;font-weight:400">(owner/repo-name)</span></label>
          <input id="sGhRepo" type="text" placeholder="e.g. RishabhRajHRMS/Protein-Carb_uat" autocomplete="off"/>
        </div>
        <div class="sdb-field">
          <label>Branch</label>
          <input id="sGhBranch" type="text" placeholder="main" autocomplete="off"/>
        </div>
        <div class="sdb-field">
          <label>Git User Name</label>
          <input id="sGitName" type="text" placeholder="YourGitHubUsername"/>
        </div>
        <div class="sdb-field">
          <label>Git Email</label>
          <input id="sGitEmail" type="email" placeholder="you@example.com"/>
        </div>
        <div class="sdb-actions">
          <button class="sdb-btn-back" onclick="skipGithubSetup()" style="flex:0.6">Skip</button>
          <button class="sdb-btn-primary" id="setupGhBtn" onclick="saveGithubSetup()">Save &amp; Finish</button>
        </div>
      </div>
    </div>

  </div>
</div>

<!-- ── Right panel: GitHub Modules ──────────────────────────────────── -->
<div id="rpanel">
  <div class="rp-head">
    <div style="display:flex;flex-direction:column;gap:2px;overflow:hidden;flex:1">
      <div class="rp-head-title">
        🐙 Modules
        <span class="rp-count" id="rp-count"></span>
      </div>
      <div style="display:flex;align-items:center;gap:.3rem;flex-wrap:wrap">
        <span class="rp-repo-badge" id="rp-repo-badge"></span>
        <span class="rp-branch-badge" id="rp-branch-badge"></span>
      </div>
    </div>
  </div>
  <div class="rp-search">
    <input type="text" id="rp-search" placeholder="Search modules…" oninput="filterModules(this.value)">
  </div>
  <div class="rp-list" id="rp-list">
    <div class="rp-loading">Loading modules…</div>
  </div>
</div>

</body>
</html>"""
    return Response(html, content_type="text/html")

@app.post("/chat")
@login_required
def chat():
    """
    Stateless single-turn chat.

    Request body:
      {
        "message": "show me all sale orders today",
        "history": [...]   // optional prior messages for context
      }

    Response:
      {
        "content": "...",
        "reasoning": "...",
        "tool_calls_made": [...],
        "iterations": 3,
        "error": null
      }
    """
    body    = request.get_json(silent=True) or {}
    message = (body.get("message") or "").strip()

  
    print(">>>>>>>>>>>>>>>>>>>>>>>>>", message)






    
    if not message:
        return jsonify({"error": "message is required"}), 400

    history = body.get("history") or []
    history.append({"role": "user", "content": message})

    try:
        agent  = make_agent()
        result = agent.chat(history)
        import json as _json
        resp_body = _json.dumps(result, default=str, ensure_ascii=False)
        return Response(resp_body, content_type="application/json; charset=utf-8")
    except Exception as e:
        _log.exception("Chat error")
        return jsonify({"error": str(e)}), 500


@app.post("/chat/direct")
@login_required
def chat_direct():
  body       = request.get_json(silent=True) or {}
  message    = (body.get("message") or "").strip()
  session_id = body.get("session_id") or _new_session_id()
  if not message:
    return jsonify({"error": "message is required"}), 400

  try:
    file_id   = _extract_file_id(message, body)
    has_file  = bool(file_id)
    read_only = has_file and _file_read_only(message, body)
    user_content = message
    if has_file:
        if read_only:
            user_content += (
                f"\n\n[Excel file attached — file_id={file_id}]\n"
                "READ ONLY: call excel_query and display the data as a table. "
                "DO NOT create any Odoo records."
            )
        else:
            user_content += (
                f"\n\n[CSV/Excel IMPORT — file_id={file_id}]\n"
                "Call excel_query FIRST to read ALL rows, then create/import records in Odoo.\n"
                "Do NOT reply with only a plan — execute tools and finish the import in this turn."
            )
    if has_file and not read_only:
        route_msg = f"import csv odoo {message}"
    else:
        route_msg = message
    agent, task_type, agent_label = route_agent(route_msg, get_odoo())
    result = agent.chat([{"role": "user", "content": user_content}])
    result["task_type"]  = task_type
    result["agent_used"] = agent_label
    if isinstance(result, dict):
        excel_tables = []
        for tc in result.get("tool_calls_made", []) or []:
            if tc.get("tool") == "excel_query" and isinstance(tc.get("result"), dict):
                r = tc["result"]
                excel_tables.append({
                    "headers": r.get("headers") or [],
                    "rows": r.get("rows") or [],
                    "total": r.get("total") or 0,
                    "filename": r.get("filename") or "table",
                })
        if excel_tables:
            result["excel_table"] = excel_tables
    result["session_id"] = session_id
    import json as _json
    resp_body = _json.dumps(result, default=str, ensure_ascii=False)
    return Response(resp_body, content_type="application/json; charset=utf-8")
  except Exception as e:
        _log.exception("Direct chat error")
        return jsonify({"error": str(e)}), 500


@app.post("/chat/session")
@login_required
def chat_session():
    """
    Stateful multi-turn chat using server-side session history.

    Request body:
      {
        "message":    "how many invoices this month?",
        "session_id": "abc123"   // omit to start a new session
      }

    Response: same as /chat, plus:
      {
        "session_id": "abc123",
        "history_length": 6
      }
    """
    body            = request.get_json(silent=True) or {}
    message         = (body.get("message") or "").strip()
    display_message = (body.get("display_message") or message.split("\n\n[")[0]).strip()
    session_id      = body.get("session_id") or _new_session_id()
    image_b64       = body.get("image_b64", "")
    image_mime      = body.get("image_mime", "image/jpeg")
    file_id         = _extract_file_id(message, body)
    has_file        = bool(file_id)
    read_only       = has_file and _file_read_only(message, body)

    if not message:
        return jsonify({"error": "message is required"}), 400

    history = _load_session(session_id)   # load from disk (empty list if new)

    has_image = bool(image_b64)
    bill_create = False
    bill_extracted = None
    if has_image:
        from .bill_image import extract_bill_from_image, wants_bill_create, format_bill_extracted
        bill_create = wants_bill_create(message)
        img_name = (body.get("image_name") or "bill.jpg").strip()
        bill_extracted = extract_bill_from_image(image_b64, image_mime, img_name)
        if bill_extracted.get("error") and not bill_extracted.get("vendor_name"):
            user_content = (
                f"{message}\n\n"
                f"[Bill image scan failed: {bill_extracted['error']}]\n"
                "Tell the user: install PaddleOCR — run: pip install paddlepaddle paddleocr, or use a clearer bill photo."
            )
        elif not bill_create:
            # Read-only: return formatted data — never call create_vendor_bill
            read_reply = format_bill_extracted(bill_extracted)
            history.append({"role": "user", "content": message, "display": display_message})
            history.append({"role": "assistant", "content": read_reply})
            _save_session(session_id, history)
            return jsonify({
                "content": read_reply,
                "tool_calls_made": [],
                "iterations": 0,
                "error": None,
                "session_id": session_id,
                "history_length": len(history),
                "bill_read_only": True,
            })
        else:
            import json as _json_img
            bill_json = _json_img.dumps(
                {k: v for k, v in bill_extracted.items() if k not in ("b64",)},
                ensure_ascii=False, indent=2,
            )
            image_id = bill_extracted.get("image_id", "")
            user_content = (
                f"{message}\n\n"
                f"[VENDOR BILL extracted from uploaded image]\n{bill_json}\n\n"
                f"MANDATORY: Call create_vendor_bill NOW with the extracted data.\n"
                f"Use image_id=\"{image_id}\" to attach the bill image.\n"
                f"Do NOT say you cannot read images — data is already extracted above."
            )
    else:
        user_content = message

    if has_file:
        if read_only:
            user_content += (
                f"\n\n[Excel file attached — file_id={file_id}]\n"
                "READ ONLY: call excel_query and display the data as a table. "
                "DO NOT create any Odoo records."
            )
        else:
            user_content += (
                f"\n\n[CSV/Excel IMPORT — file_id={file_id}]\n"
                "Call excel_query FIRST to read ALL rows, then create/import records in Odoo.\n"
                "Do NOT reply with only a plan — execute tools and finish the import in this turn."
            )

    # ── RAG context injection (skip for file/image imports — keeps agent focused) ──
    if not has_file and not has_image:
        try:
            from .rag import search as _rag_search
            rag_hits = _rag_search(message, n_results=6).get("results", [])
            # Only inject chunks with relevance score >= 0.35
            rag_hits = [h for h in rag_hits if h.get("score", 0) >= 0.35]
            if rag_hits:
                ctx_blocks = "\n\n---\n\n".join(
                    f"📄 Source: {h['filename']} (relevance: {h['score']})\n{h['text']}"
                    for h in rag_hits
                )
                user_content = (
                    f"<knowledge_base>\n{ctx_blocks}\n</knowledge_base>\n\n"
                    f"Use the knowledge above ONLY if directly relevant. "
                    f"For Odoo operations, always use tools to get live data.\n\n"
                    f"{user_content}"
                )
                _log.info("RAG: injected %d chunks (score>=0.35) for query '%s…'",
                          len(rag_hits), message[:50])
        except Exception as _rag_err:
            _log.debug("RAG injection skipped: %s", _rag_err)

    history.append({"role": "user", "content": user_content, "display": display_message})

    try:
        if has_file and not read_only:
            route_msg = f"import csv odoo {message}"
        elif has_image and bill_create:
            route_msg = f"create vendor bill from image {message}"
        else:
            route_msg = message
        agent, task_type, agent_label = route_agent(route_msg, get_odoo())
        # File/image imports: isolated context so prior chat history doesn't block tools.
        agent_messages = (
            [{"role": "user", "content": user_content}]
            if (has_file or (has_image and bill_create)) else history
        )
        result = agent.chat(agent_messages)
        result['task_type']  = task_type
        result['agent_used'] = agent_label

        history.append({"role": "assistant", "content": result.get("content") or ""})
        _save_session(session_id, history)

        tool_calls = result.get("tool_calls_made") or []

        # If any tool call returned Excel/CSV query results, append a
        # plain-text fenced table to the assistant content so the UI shows
        # all headers/columns (the model's summary may omit some columns).
        try:
          extra_tables = []
          for tc in tool_calls:
            if tc.get("tool") == "excel_query" and isinstance(tc.get("result"), dict):
              r = tc.get("result")
              headers = r.get("headers") or []
              rows = r.get("rows") or []
              total = r.get("total") or len(rows)
              # Build a markdown-friendly table (pipe-separated) including all headers
              # and the returned rows. Show up to 500 rows to avoid extremely large responses.
              lines = []
              # Header row
              lines.append('| ' + ' | '.join(headers) + ' |')
              # Separator
              lines.append('| ' + ' | '.join(['---'] * len(headers)) + ' |')
              # Rows
              for rrow in rows[:500]:
                # Ensure each row has same number of columns
                cells = [str(c) if c is not None else '' for c in rrow]
                # Pad if needed
                if len(cells) < len(headers):
                  cells += [''] * (len(headers) - len(cells))
                lines.append('| ' + ' | '.join(cells) + ' |')
              if total > len(rows):
                lines.append(f'\n[Showing {len(rows)} of {total} rows]')
              extra_tables.append('\n'.join(lines))
          if extra_tables:
            addon = ''
            for t in extra_tables:
              addon += '\n\n```text\n' + t + '\n```\n'
            result['content'] = (result.get('content') or '') + addon
        except Exception:
          pass

        excel_tables = []
        for tc in tool_calls:
            if tc.get("tool") == "excel_query" and isinstance(tc.get("result"), dict):
                r = tc["result"]
                excel_tables.append({
                    "headers": r.get("headers") or [],
                    "rows": r.get("rows") or [],
                    "total": r.get("total") or 0,
                    "filename": r.get("filename") or "table",
                })
        if excel_tables:
            result["excel_table"] = excel_tables

        open_records = [
            tc["result"] for tc in tool_calls
            if tc.get("tool") == "odoo_open_record"
            and isinstance(tc.get("result"), dict) and tc["result"].get("url")
        ]
        exports = [
            tc["result"] for tc in tool_calls
            if tc.get("tool") in ("export_to_csv", "create_excel_file")
            and isinstance(tc.get("result"), dict) and tc["result"].get("content_b64")
        ]

        result["session_id"]     = session_id
        result["history_length"] = len(history)
        result["open_records"]   = open_records
        result["exports"]        = exports

        import json as _json
        resp_body = _json.dumps(result, default=str, ensure_ascii=False)
        print("...................resp_body",resp_body)
        return Response(resp_body, content_type="application/json; charset=utf-8")

    except Exception as e:
        _log.exception("Chat session error")
        if history and history[-1].get("role") == "user":
            history.pop()
        return jsonify({"error": str(e), "content": f"⚠️ Server error: {e}"}), 500


import re as _re
_RAG_PREFIX_RE = _re.compile(
    r"^<knowledge_base>.*?</knowledge_base>\s*Use the knowledge above if relevant to answer:\s*",
    _re.DOTALL,
)

def _strip_rag_prefix(content):
    if isinstance(content, str):
        return _RAG_PREFIX_RE.sub("", content).strip()
    return content


_FILE_READ_KW   = ("read", "show", "display", "send me", "what is in",
                   "what's in", "check", "preview", "view", "print",
                   "tell me", "give me", "jo", "batavo", "apo")
_FILE_CREATE_KW = ("import", "create", "add to", "save", "insert",
                   "upload to", "banavo", "create karo")


def _file_read_only(message: str, body: dict | None = None) -> bool:
    """True when the user wants to read/display a file, not import it."""
    if (body or {}).get("read_only_file"):
        return True
    msg = message.lower()
    wants_read   = any(k in msg for k in _FILE_READ_KW)
    wants_create = any(k in msg for k in _FILE_CREATE_KW)
    return wants_read and not wants_create


def _extract_file_id(message: str, body: dict | None = None) -> str:
    """Return file_id from request body or embedded message hint."""
    body = body or {}
    fid = (body.get("file_id") or "").strip()
    if fid:
        return fid
    import re as _re_fid
    m = _re_fid.search(r'file_id[=:\s"]+([a-f0-9]{8,16})', message, _re_fid.I)
    return m.group(1) if m else ""


@app.get("/chat/session/<session_id>")
@login_required
def get_session_messages(session_id: str):
    """Return stored messages for a session (for reloading chat history in the UI)."""
    messages = _load_session(session_id)
    visible = []
    for m in messages:
        if m.get("role") not in ("user", "assistant"):
            continue
        if m["role"] == "user" and m.get("display"):
            content = m["display"]
        else:
            content = _strip_rag_prefix(m.get("content", ""))
        visible.append({"role": m["role"], "content": content})
    return jsonify({"session_id": session_id, "messages": visible, "found": bool(messages)})


@app.delete("/chat/session/<session_id>")
@login_required
def clear_session(session_id: str):
    _session_path(session_id).unlink(missing_ok=True)
    return jsonify({"session_id": session_id, "cleared": True})


# ──────────────────────────── /file/parse ────────────────────────────────────

@app.post("/file/parse")
@login_required
def file_parse():
    """
    Parse an uploaded CSV or Excel file.
    Body: {"file_b64": "<base64>", "file_name": "data.csv", "file_mime": "text/csv"}
    Returns: {"headers": [...], "rows": [[...], ...], "total": N, "filename": "..."}
    """
    import base64
    body      = request.get_json(silent=True) or {}
    file_b64  = body.get("file_b64", "")
    file_name = (body.get("file_name") or "file").lower()

    if not file_b64:
        return jsonify({"error": "file_b64 is required"}), 400

    try:
        raw = base64.b64decode(file_b64)
    except Exception as e:
        return jsonify({"error": f"Invalid base64: {e}"}), 400

    try:
        if file_name.endswith((".xlsx", ".xls")):
            try:
                import openpyxl
                import io as _io
                wb = openpyxl.load_workbook(_io.BytesIO(raw), read_only=True, data_only=True)
                ws = wb.active
                all_rows = [
                    [str(c.value) if c.value is not None else "" for c in row]
                    for row in ws.iter_rows()
                ]
                wb.close()
                all_rows = [r for r in all_rows if any(c.strip() for c in r)]
            except ImportError:
                return jsonify({"error": "openpyxl not installed. Run: pip install openpyxl"}), 400
        else:
            text = raw.decode("utf-8-sig")
            reader = csv.reader(io.StringIO(text))
            all_rows = [r for r in reader if any(c.strip() for c in r)]

        if not all_rows:
            return jsonify({"error": "File is empty"}), 400

        headers   = all_rows[0]
        rows      = all_rows[1:]
        file_name = body.get("file_name", "file")

        import uuid as _uuid
        file_id = _uuid.uuid4().hex[:12]
        store_excel(file_id, file_name, headers, rows, len(rows))

        return jsonify({
            "file_id":  file_id,
            "headers":  headers,
            "rows":     rows[:5],
            "total":    len(rows),
            "filename": file_name,
        })
    except Exception as e:
        _log.exception("File parse error")
        return jsonify({"error": f"Failed to parse file: {e}"}), 500


# ──────────────────────────── /rag/* ─────────────────────────────────────────

@app.post("/rag/upload")
@login_required
def rag_upload():
    """
    Upload a document into the RAG knowledge base.
    Body: {"file_b64": "<base64>", "file_name": "manual.pdf", "file_mime": "application/pdf"}
    Also accepts plain-text body: {"text": "...", "filename": "note.txt"}
    """
    import base64
    from .rag import add_document, pdf_to_text

    body      = request.get_json(silent=True) or {}
    file_name = (body.get("file_name") or body.get("filename") or "document.txt").strip()
    file_b64  = body.get("file_b64", "")
    raw_text  = body.get("text", "")

    try:
        if file_b64:
            raw = base64.b64decode(file_b64)
            fn  = file_name.lower()
            if fn.endswith(".pdf"):
                text = pdf_to_text(raw)
            elif fn.endswith((".xlsx", ".xls")):
                import io as _io
                import openpyxl
                wb = openpyxl.load_workbook(_io.BytesIO(raw), read_only=True, data_only=True)
                lines = []
                for sheet in wb.worksheets:
                    lines.append(f"=== Sheet: {sheet.title} ===")
                    for row in sheet.iter_rows(values_only=True):
                        row_values = [str(c) if c is not None else "" for c in row]
                        if any(v.strip() for v in row_values):
                            lines.append("\t".join(row_values))
                wb.close()
                text = "\n".join(lines)
            elif fn.endswith(".csv"):
                import csv as _csv, io as _io
                reader = _csv.reader(_io.StringIO(raw.decode("utf-8-sig", errors="replace")))
                text = "\n".join("\t".join(row) for row in reader)
            else:
                text = raw.decode("utf-8-sig", errors="replace")
        elif raw_text:
            text = raw_text
        else:
            return jsonify({"error": "Provide file_b64 or text"}), 400

        result = add_document(file_name, text)
        return jsonify(result)
    except Exception as e:
        _log.exception("RAG upload error")
        return jsonify({"error": str(e)}), 500


@app.get("/rag/documents")
@login_required
def rag_list():
    """List all indexed documents."""
    from .rag import list_documents
    return jsonify({"documents": list_documents()})


@app.delete("/rag/documents/<doc_id>")
@login_required
def rag_delete(doc_id: str):
    """Delete a document by doc_id."""
    from .rag import delete_document
    return jsonify(delete_document(doc_id))


@app.get("/rag")
@login_required
def rag_ui():
    """Simple Knowledge Base management page."""
    html = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Cognitive AI – Knowledge Base</title>
  <style>
    *{box-sizing:border-box;margin:0;padding:0}
    body{font-family:system-ui,sans-serif;background:#f9f9fb;color:#1a1a1a;padding:2rem}
    h1{font-size:1.2rem;font-weight:700;margin-bottom:1.5rem}
    nav{margin-bottom:1.5rem}
    nav a{color:#6366f1;text-decoration:none;font-size:.85rem;margin-right:1rem}
    .card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:1.4rem;margin-bottom:1.5rem;max-width:680px}
    h2{font-size:.9rem;font-weight:700;color:#374151;margin-bottom:1rem}
    label{display:block;font-size:.78rem;color:#555;margin-bottom:.3rem;margin-top:.7rem}
    input[type=file],input[type=text]{width:100%;border:1px solid #e0e0e0;border-radius:6px;padding:.45rem .7rem;font-size:.85rem;background:#fff;color:#1a1a1a}
    button{background:#6366f1;color:#fff;border:none;border-radius:6px;padding:.45rem 1rem;font-size:.82rem;cursor:pointer;margin-top:.8rem;font-weight:600}
    button:hover{background:#4f46e5}
    button.danger{background:#dc2626}
    button.danger:hover{background:#b91c1c}
    .msg{border-radius:6px;padding:.45rem .8rem;font-size:.8rem;margin-top:.7rem;display:none}
    .msg.ok{display:block;background:#f0fdf4;border:1px solid #bbf7d0;color:#16a34a}
    .msg.err{display:block;background:#fef2f2;border:1px solid #fecaca;color:#dc2626}
    table{width:100%;border-collapse:collapse;font-size:.82rem}
    th,td{border:1px solid #e5e7eb;padding:.4rem .7rem;text-align:left}
    th{background:#f3f4f6;color:#6b7280;font-weight:600}
    #doc-table tr td:last-child{text-align:center}
  </style>
</head>
<body>
  <nav><a href="/chat">← Back to Chat</a></nav>
  <h1>📚 Knowledge Base</h1>

  <div class="card">
    <h2>Upload Document</h2>
    <label>File (PDF, TXT, CSV, Excel)</label>
    <input type="file" id="fileInput" accept=".pdf,.txt,.csv,.md,.xlsx,.xls">
    <div id="uploadMsg" class="msg"></div>
    <button onclick="uploadDoc()">Upload & Index</button>
  </div>

  <div class="card">
    <h2>Indexed Documents</h2>
    <table>
      <thead><tr><th>Filename</th><th>Chunks</th><th>Doc ID</th><th>Action</th></tr></thead>
      <tbody id="doc-table"><tr><td colspan=4 style="color:#9ca3af">Loading…</td></tr></tbody>
    </table>
  </div>

<script>
  async function loadDocs() {
    const res  = await fetch('/rag/documents');
    const data = await res.json();
    const tbody = document.getElementById('doc-table');
    if (!data.documents || !data.documents.length) {
      tbody.innerHTML = '<tr><td colspan=4 style="color:#9ca3af">No documents indexed yet.</td></tr>';
      return;
    }
    tbody.innerHTML = data.documents.map(d => `
      <tr>
        <td>${d.filename}</td>
        <td>${d.chunks}</td>
        <td style="font-family:monospace;font-size:.75rem">${d.doc_id}</td>
        <td><button class="danger" onclick="deleteDoc('${d.doc_id}')">Delete</button></td>
      </tr>`).join('');
  }

  async function uploadDoc() {
    const file = document.getElementById('fileInput').files[0];
    const msg  = document.getElementById('uploadMsg');
    if (!file) { showMsg(msg, 'err', 'Select a file first.'); return; }
    const reader = new FileReader();
    reader.onload = async e => {
      const b64 = btoa(String.fromCharCode(...new Uint8Array(e.target.result)));
      try {
        const res  = await fetch('/rag/upload', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({file_b64: b64, file_name: file.name, file_mime: file.type})
        });
        const data = await res.json();
        if (data.error) showMsg(msg, 'err', '⚠ ' + data.error);
        else { showMsg(msg, 'ok', `✓ Indexed ${data.chunks} chunks from "${data.filename}"`); loadDocs(); }
      } catch(e) { showMsg(msg, 'err', '⚠ ' + e.message); }
    };
    reader.readAsArrayBuffer(file);
  }

  async function deleteDoc(doc_id) {
    if (!confirm('Delete this document from the knowledge base?')) return;
    const res  = await fetch('/rag/documents/' + doc_id, {method: 'DELETE'});
    const data = await res.json();
    if (data.error) alert('Error: ' + data.error);
    else loadDocs();
  }

  function showMsg(el, type, text) {
    el.className = 'msg ' + type;
    el.textContent = text;
    if (type === 'ok') setTimeout(() => el.className = 'msg', 4000);
  }

  loadDocs();
</script>
</body>
</html>"""
    return Response(html, content_type="text/html")


# ──────────────────────── /v1/chat/completions (OpenAI-compatible) ────────────
# Lets any OpenAI SDK / ChatGPT plugin / LangChain call this server directly.
# Set base_url="http://localhost:8765/v1" and any api_key in your OpenAI client.

@app.post("/v1/chat/completions")
@api_auth_required
def openai_chat():
    """
    OpenAI-compatible chat completions endpoint.
    Accepts the standard OpenAI messages format and runs the DeepSeek agentic loop.

    Compatible with: OpenAI Python SDK, LangChain, LlamaIndex, n8n, Flowise,
                     any tool that supports a custom OpenAI base_url.

    Example (Python):
        from openai import OpenAI
        client = OpenAI(api_key="any", base_url="http://localhost:8765/v1")
        resp = client.chat.completions.create(
            model="odoo-agent",
            messages=[{"role": "user", "content": "show me today's invoices"}]
        )
        print(resp.choices[0].message.content)
    """
    body     = request.get_json(silent=True) or {}
    messages = body.get("messages") or []
    stream   = body.get("stream", False)

    if not messages:
        return jsonify({"error": {"message": "messages is required", "type": "invalid_request_error"}}), 400

    # Extract the last user message for the agentic loop
    # Pass full history so context is preserved
    try:
        agent  = make_agent()
        result = agent.chat(messages)
    except Exception as e:
        _log.exception("OpenAI-compat chat error")
        return jsonify({"error": {"message": str(e), "type": "server_error"}}), 500

    # Return in OpenAI response format
    import time as _time
    response = {
        "id": f"chatcmpl-odoo-{int(_time.time())}",
        "object": "chat.completion",
        "created": int(_time.time()),
        "model": cfg.deepseek_model,
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": result["content"],
            },
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        },
        # Extra fields (not in OpenAI spec but useful)
        "odoo_tool_calls": result.get("tool_calls_made", []),
        "iterations": result.get("iterations", 0),
    }
    return jsonify(response)


@app.get("/v1/models")
def openai_models():
    """OpenAI-compatible model list — required by some clients."""
    return jsonify({
        "object": "list",
        "data": [
            {"id": "odoo-agent",       "object": "model", "owned_by": "odoo-universal-mcp"},
            {"id": "deepseek-chat",    "object": "model", "owned_by": "deepseek"},
            {"id": "deepseek-reasoner","object": "model", "owned_by": "deepseek"},
        ]
    })


# ─────────────────────────────── /mcp ────────────────────────────────────────
# MCP JSON-RPC 2.0 — compatible with Claude Desktop, Claude Code, and any
# MCP client that speaks the 2024-11-05 protocol version.

@app.get("/mcp")
def mcp_info():
    """Browser-friendly info page for the MCP endpoint."""
    tools = [t["function"]["name"] for t in TOOL_DEFINITIONS]
    html = f"""<!DOCTYPE html>
<html>
<head>
  <title>Odoo Universal MCP Server</title>
  <style>
    body {{ font-family: monospace; background: #111; color: #eee; padding: 2rem; }}
    h1 {{ color: #4fc; }} h2 {{ color: #adf; margin-top: 2rem; }}
    .badge {{ display:inline-block; background:#1a3; color:#fff; border-radius:4px; padding:2px 8px; margin:2px; font-size:.85em; }}
    .ok {{ color: #4fc; }} .info {{ color: #adf; }}
    pre {{ background:#222; padding:1rem; border-radius:6px; overflow-x:auto; }}
    table {{ border-collapse:collapse; width:100%; }}
    td,th {{ border:1px solid #333; padding:.4rem .8rem; text-align:left; }}
    th {{ background:#222; color:#adf; }}
  </style>
</head>
<body>
  <h1>&#x1F916; Odoo Universal MCP Server</h1>
  <p class="ok">&#x2713; Server is running &nbsp;|&nbsp;
     <span class="info">Protocol: MCP 2024-11-05</span> &nbsp;|&nbsp;
     <span class="info">Odoo: {cfg.odoo_url} ({cfg.odoo_db})</span>
  </p>

  <h2>Endpoints</h2>
  <table>
    <tr><th>Method</th><th>URL</th><th>For</th><th>Description</th></tr>
    <tr><td>POST</td><td>/mcp</td><td>Claude Desktop / Claude Code / Cursor / Zed</td><td>MCP JSON-RPC 2.0</td></tr>
    <tr><td>POST</td><td>/chat</td><td>Any HTTP client</td><td>Stateless DeepSeek agentic chat</td></tr>
    <tr><td>POST</td><td>/chat/session</td><td>Any HTTP client</td><td>Stateful multi-turn chat</td></tr>
    <tr><td>POST</td><td>/v1/chat/completions</td><td>OpenAI SDK / LangChain / n8n / Flowise</td><td>OpenAI-compatible format</td></tr>
    <tr><td>GET</td><td><a href="/v1/models" style="color:#4fc">/v1/models</a></td><td>OpenAI SDK</td><td>Model list</td></tr>
    <tr><td>GET</td><td><a href="/health" style="color:#4fc">/health</a></td><td>Monitoring</td><td>Odoo + DeepSeek status</td></tr>
    <tr><td>GET</td><td><a href="/tools" style="color:#4fc">/tools</a></td><td>Reference</td><td>List all available tools</td></tr>
  </table>

  <h2>Available Tools ({len(tools)})</h2>
  <div>{"".join(f'<span class="badge">{t}</span>' for t in tools)}</div>

  <h2>Connect from Claude Code</h2>
  <pre>claude mcp add odoo --transport http http://localhost:{cfg.port}/mcp</pre>

  <h2>Connect from Claude Desktop</h2>
  <pre>{{
  "mcpServers": {{
    "odoo": {{
      "url": "http://localhost:{cfg.port}/mcp"
    }}
  }}
}}</pre>

  <h2>Test with curl</h2>
  <pre>curl -X POST http://localhost:{cfg.port}/mcp \\
  -H "Content-Type: application/json" \\
  -d '{{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{{}}}}'</pre>
</body>
</html>"""
    return Response(html, content_type="text/html")


@app.post("/mcp")
@api_auth_required
def mcp():
    try:
        rpc = request.get_json(force=True, silent=True) or {}
    except Exception:
        return _mcp_err(None, -32700, "Parse error")

    rpc_id = rpc.get("id")
    method = rpc.get("method", "")
    params = rpc.get("params") or {}

    # MCP notifications have no "id" — silently acknowledge, no response
    if rpc_id is None and method.startswith("notifications/"):
        return Response("", status=204)

    try:
        if method == "initialize":
            result = _mcp_initialize(params)
        elif method in ("ping", "notifications/initialized"):
            result = {}
        elif method == "tools/list":
            result = _mcp_tools_list()
        elif method == "tools/call":
            result = _mcp_tools_call(params)
        elif method == "resources/list":
            result = {"resources": []}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        elif method == "logging/setLevel":
            result = {}
        elif method == "completion/complete":
            result = {"completion": {"values": [], "total": 0, "hasMore": False}}
        else:
            _log.warning("MCP unknown method: %s", method)
            return _mcp_err(rpc_id, -32601, f"Method not found: {method}")
    except Exception as e:
        _log.exception("MCP method %s failed", method)
        return _mcp_err(rpc_id, -32603, str(e))

    return _mcp_ok(rpc_id, result)


def _mcp_initialize(_params):
    return {
        "protocolVersion": "2024-11-05",
        "capabilities":    {"tools": {"listChanged": False}},
        "serverInfo":      {"name": "odoo-universal-mcp", "version": "1.0.0"},
    }


def _mcp_tools_list():
    tools = []
    for td in TOOL_DEFINITIONS:
        fn = td["function"]
        tools.append({
            "name":        fn["name"],
            "description": fn.get("description", ""),
            "inputSchema": fn.get("parameters", {}),
        })
    return {"tools": tools}


def _mcp_tools_call(params):
    name = params.get("name")
    args = params.get("arguments") or {}
    if not name:
        raise ValueError("'name' is required in tools/call params")

    result, elapsed = execute_tool(
        name, args, get_odoo(),
        allow_mutations=cfg.allow_mutations,
        blocked_models=cfg.blocked_models,
        extra_cfg=_build_extra_cfg(),
    )

    if "error" in result:
        return {"content": [{"type": "text", "text": result["error"]}],
                "isError": True}

    return {"content": [{"type": "text",
                         "text": json.dumps(result, default=str, ensure_ascii=False)}],
            "isError": False}


def _mcp_ok(rpc_id, result):
    payload = json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": result},
                          default=str, ensure_ascii=False)
    return Response(payload, content_type="application/json")


def _mcp_err(rpc_id, code, message):
    payload = json.dumps({"jsonrpc": "2.0", "id": rpc_id,
                           "error": {"code": code, "message": message}})
    return Response(payload, content_type="application/json", status=200)


# ─────────────────────────────── helpers ─────────────────────────────────────

def _new_session_id() -> str:
    import uuid
    return uuid.uuid4().hex[:12]


# ─────────────────────────────── entrypoint ──────────────────────────────────

def main():
    errors = cfg.validate()
    if errors:
        for e in errors:
            _log.warning("Config warning: %s", e)

    ensure_default_admin()

    if cfg.auth_enabled:
        _log.info("Auth ENABLED — login required at /login")
    else:
        _log.info("Auth DISABLED — open access (set AUTH_ENABLED=true to enable)")

    _log.info("Starting Odoo Universal MCP Server")
    _log.info("  Odoo  → %s  (db: %s)", cfg.odoo_url, cfg.odoo_db)
    _log.info("  Model → %s", cfg.deepseek_model)
    _log.info("  MCP   → http://%s:%s/mcp", cfg.host, cfg.port)
    _log.info("  Chat  → http://%s:%s/chat", cfg.host, cfg.port)
    _log.info("  Mode  → multi-user / per-session OdooClient pool (TTL=%ds)", _POOL_TTL)
    _log.info("  Prod  → use ./run_gunicorn.sh  (GUNICORN_TIMEOUT=%ds recommended)",
              cfg.gunicorn_timeout)

    try:
        from .bill_image import ocr_available
        ocr_ok, ocr_msg = ocr_available()
        if ocr_ok:
            _log.info("  Bill OCR → ready (PaddleOCR + DeepSeek)")
        else:
            _log.warning("  Bill OCR → not ready: %s", ocr_msg)
    except Exception as _ocr_e:
        _log.warning("  Bill OCR → check failed: %s", _ocr_e)

    # Start background pool cleanup thread
    threading.Thread(target=_pool_cleanup_worker, daemon=True, name="pool-cleanup").start()

    # Auto-index Odoo schema for RAG context injection — indexes ALL projects
    def _schema_index_worker():
        import time as _time
        _time.sleep(5)  # give the server a moment to finish starting

        from .schema_indexer import index_schema, schema_count
        from .projects import _load as _load_projects

        indexed = set()

        # Index every project saved in projects.json
        try:
            all_projects = _load_projects()
            for username, projects in all_projects.items():
                for project in projects:
                    db  = project.get("odoo_db", "").strip()
                    url = project.get("odoo_url", "").strip()
                    usr = project.get("odoo_user", "admin")
                    pwd = project.get("odoo_password", "admin")
                    if not db or db in indexed:
                        continue
                    indexed.add(db)
                    try:
                        _log.info("Schema RAG: indexing project '%s' db=%s …",
                                  project.get("name", ""), db)
                        client = OdooClient(url=url, db=db, username=usr, password=pwd)
                        n = index_schema(client, db)
                        _log.info("Schema RAG: indexed %d models for db=%s ✓", n, db)
                    except Exception as _e:
                        _log.warning("Schema RAG: failed for db=%s — %s", db, _e)
        except Exception as _e:
            _log.warning("Schema RAG: projects load failed — %s", _e)

        # Also index the .env default DB if not already done
        if cfg.odoo_db and cfg.odoo_db not in indexed:
            try:
                _log.info("Schema RAG: indexing default db=%s …", cfg.odoo_db)
                client = OdooClient(url=cfg.odoo_url, db=cfg.odoo_db,
                                    username=cfg.odoo_user, password=cfg.odoo_password)
                n = index_schema(client, cfg.odoo_db)
                _log.info("Schema RAG: indexed %d models for db=%s ✓", n, cfg.odoo_db)
            except Exception as _e:
                _log.warning("Schema RAG: default db=%s failed — %s", cfg.odoo_db, _e)

    threading.Thread(target=_schema_index_worker, daemon=True, name="schema-indexer").start()

    app.run(host=cfg.host, port=cfg.port, debug=False, threaded=True)


if __name__ == "__main__":
    # Allow running as: python server.py
    # Adjust sys.path so relative imports work
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from odoo_universal_mcp.config import cfg
    from odoo_universal_mcp.odoo_client import OdooClient
    from odoo_universal_mcp.agent import DeepSeekAgent
    from odoo_universal_mcp.tools import TOOL_DEFINITIONS, execute_tool
    main()
