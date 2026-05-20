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
import csv
import io
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, request, jsonify, Response, session, redirect, url_for

from .config import cfg
from .odoo_client import OdooClient
from .agent import DeepSeekAgent
from .tools import TOOL_DEFINITIONS, execute_tool
from .auth import (login_required, api_auth_required, require_role,
                   verify_user, ensure_default_admin, get_all_users,
                   add_user, remove_user, change_password, set_active)

# ── logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
_log = logging.getLogger("odoo_mcp")

# ── Flask app ─────────────────────────────────────────────────────────────────
app = Flask(__name__)
app.json.ensure_ascii = False
app.secret_key = cfg.secret_key

# ── shared singletons ─────────────────────────────────────────────────────────
_odoo: OdooClient | None = None

# In-memory session store: {session_id: [messages]}
_sessions: dict[str, list] = {}


def get_odoo() -> OdooClient:
    global _odoo
    if _odoo is None:
        _odoo = OdooClient(
            url=cfg.odoo_url,
            db=cfg.odoo_db,
            username=cfg.odoo_user,
            password=cfg.odoo_password,
        )
    return _odoo


def make_agent() -> DeepSeekAgent:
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
        system_prompt=cfg.system_prompt,
    )


# ─────────────────────────── /login  /logout  /admin ─────────────────────────

_LOGIN_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Odoo AI — Login</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;
          display:flex;align-items:center;justify-content:center;min-height:100vh}}
    .card{{background:#161b22;border:1px solid #30363d;border-radius:12px;
           padding:2.5rem 2rem;width:100%;max-width:380px}}
    h1{{font-size:1.3rem;margin-bottom:.3rem;color:#e6edf3}}
    .sub{{color:#8b949e;font-size:.85rem;margin-bottom:2rem}}
    label{{display:block;font-size:.82rem;color:#8b949e;margin-bottom:.3rem}}
    input{{width:100%;background:#0d1117;border:1px solid #30363d;border-radius:6px;
           padding:.6rem .9rem;color:#e6edf3;font-size:.95rem;margin-bottom:1.1rem;outline:none}}
    input:focus{{border-color:#58a6ff}}
    button{{width:100%;background:#238636;color:#fff;border:none;border-radius:6px;
            padding:.7rem;font-size:1rem;cursor:pointer;font-weight:600}}
    button:hover{{background:#2ea043}}
    .error{{background:#3d1a1a;border:1px solid #f85149;color:#f85149;
            border-radius:6px;padding:.6rem .9rem;margin-bottom:1rem;font-size:.85rem}}
    .logo{{font-size:2rem;text-align:center;margin-bottom:1rem}}
  </style>
</head>
<body>
  <div class="card">
    <div class="logo">🤖</div>
    <h1>Odoo AI Assistant</h1>
    <p class="sub">Sign in to continue</p>
    {error}
    <form method="POST">
      <label>Username</label>
      <input type="text" name="username" autofocus autocomplete="username" required>
      <label>Password</label>
      <input type="password" name="password" autocomplete="current-password" required>
      <button type="submit">Sign In</button>
    </form>
  </div>
</body>
</html>"""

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


@app.get("/login")
def login_page():
    if session.get("username") and not request.args.get("next"):
        return redirect("/chat")
    return Response(_LOGIN_HTML.format(error=""), content_type="text/html")


@app.post("/login")
def login_post():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    user = verify_user(username, password)
    if user:
        session["username"] = user["username"]
        session["role"]     = user["role"]
        session.permanent   = True
        next_url = request.args.get("next") or "/chat"
        _log.info("Login: %s (%s)", user["username"], user["role"])
        return redirect(next_url)
    err = '<div class="error">Invalid username or password.</div>'
    return Response(_LOGIN_HTML.format(error=err), content_type="text/html", status=401)


@app.get("/logout")
def logout():
    user = session.pop("username", None)
    session.pop("role", None)
    if user:
        _log.info("Logout: %s", user)
    return redirect("/login")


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

    global _odoo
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
        elif k == "GIT_USER_NAME":     cfg.git_user_name = v
        elif k == "GIT_USER_EMAIL":    cfg.git_user_email = v

    if odoo_changed:
        _odoo = None  # force fresh connection on next request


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


# ─────────────────────────────── /chat ───────────────────────────────────────

@app.get("/chat")
@login_required
def chat_ui():
    """Browser chat UI — send messages to DeepSeek + Odoo via a simple web page."""
    is_admin = session.get("role") == "admin"
    username = session.get("username", "User")
    initials = "".join(p[0].upper() for p in username.split()[:2]) or username[:2].upper()
    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>CF AI – Odoo Assistant</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;background:#000;color:#e8e8e8;height:100vh;display:flex;overflow:hidden}}

    /* ── Sidebar ── */
    #sidebar{{width:240px;min-width:240px;background:#0a0a0a;border-right:1px solid #1c1c1c;display:flex;flex-direction:column;height:100vh;transition:transform .2s}}
    #sidebar.collapsed{{transform:translateX(-240px);position:absolute;z-index:200}}
    .sb-brand{{padding:1rem 1rem .75rem;display:flex;align-items:center;gap:.6rem;border-bottom:1px solid #1c1c1c}}
    .sb-logo{{width:28px;height:28px;background:linear-gradient(135deg,#6366f1,#8b5cf6);border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:.9rem;flex-shrink:0}}
    .sb-brand-name{{font-size:.9rem;font-weight:700;color:#fff}}
    .sb-brand-sub{{font-size:.68rem;color:#555;margin-top:1px}}
    .sb-new{{margin:10px 10px 0;background:#1a1a1a;border:1px solid #2a2a2a;border-radius:8px;color:#ccc;font-size:.82rem;padding:.55rem .8rem;cursor:pointer;display:flex;align-items:center;gap:.5rem;transition:background .15s;width:calc(100% - 20px)}}
    .sb-new:hover{{background:#222;border-color:#404040;color:#fff}}
    .sb-new kbd{{margin-left:auto;background:#111;border:1px solid #333;border-radius:4px;padding:1px 5px;font-size:.7rem;color:#555;font-family:inherit}}
    .sb-section{{padding:.6rem 1rem .3rem;font-size:.65rem;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#444}}
    #sb-history{{flex:1;overflow-y:auto;padding:0 8px}}
    #sb-history::-webkit-scrollbar{{width:4px}}
    #sb-history::-webkit-scrollbar-thumb{{background:#2a2a2a;border-radius:2px}}
    .sb-item{{display:flex;align-items:center;gap:.4rem;padding:.5rem .6rem;border-radius:6px;cursor:pointer;font-size:.8rem;color:#888;transition:all .12s;margin-bottom:2px}}
    .sb-item:hover{{background:#141414;color:#ccc}}
    .sb-item.active{{background:#1a1a1a;color:#e8e8e8;border:1px solid #2a2a2a}}
    .sb-item-icon{{font-size:.75rem;flex-shrink:0}}
    .sb-item-name{{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .sb-bottom{{border-top:1px solid #1c1c1c;padding:.7rem .7rem}}
    .sb-link{{display:flex;align-items:center;gap:.5rem;padding:.4rem .5rem;border-radius:6px;font-size:.78rem;color:#555;cursor:pointer;text-decoration:none;background:none;border:none;width:100%;transition:all .12s}}
    .sb-link:hover{{color:#aaa;background:#141414}}
    .sb-avatar{{display:flex;align-items:center;gap:.5rem;padding:.4rem .5rem;border-radius:6px;margin-top:4px}}
    .sb-av-circle{{width:26px;height:26px;background:#2a2a2a;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:.72rem;font-weight:700;color:#aaa;flex-shrink:0}}
    .sb-av-name{{font-size:.78rem;color:#666;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}

    /* ── Main ── */
    #main{{flex:1;display:flex;flex-direction:column;height:100vh;overflow:hidden}}
    #topbar{{height:44px;border-bottom:1px solid #1c1c1c;display:flex;align-items:center;padding:0 1rem;gap:.6rem;flex-shrink:0}}
    .tb-ham{{background:none;border:none;color:#555;cursor:pointer;padding:.25rem;border-radius:4px;font-size:1rem;line-height:1}}
    .tb-ham:hover{{color:#aaa;background:#1a1a1a}}
    #tb-title{{font-size:.85rem;font-weight:600;color:#aaa;flex:1;margin-left:.2rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .tb-badge{{background:#1a1a1a;border:1px solid #2a2a2a;color:#555;font-size:.65rem;padding:2px 7px;border-radius:8px}}
    .tb-link{{color:#444;font-size:.75rem;text-decoration:none;padding:.2rem .4rem;border-radius:4px;transition:color .12s}}
    .tb-link:hover{{color:#aaa;background:#111}}
    .tb-new{{background:#1a1a1a;border:1px solid #2a2a2a;color:#888;border-radius:6px;padding:.3rem .7rem;font-size:.75rem;cursor:pointer;transition:all .12s;white-space:nowrap}}
    .tb-new:hover{{background:#222;color:#ccc}}

    /* ── Messages ── */
    #messages{{flex:1;overflow-y:auto;padding:1.5rem 1rem;display:flex;flex-direction:column;gap:.9rem}}
    #messages::-webkit-scrollbar{{width:4px}}
    #messages::-webkit-scrollbar-thumb{{background:#1c1c1c;border-radius:2px}}

    /* ── Welcome ── */
    #welcome{{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:2rem 1rem;text-align:center}}
    .wlc-icon{{width:52px;height:52px;background:linear-gradient(135deg,#6366f1,#8b5cf6);border-radius:16px;display:flex;align-items:center;justify-content:center;font-size:1.6rem;margin:0 auto 1rem}}
    #welcome h2{{font-size:1.4rem;font-weight:700;color:#e8e8e8;margin-bottom:.4rem}}
    #welcome p{{font-size:.85rem;color:#555;max-width:360px;line-height:1.5}}
    .wlc-chips{{display:flex;flex-wrap:wrap;gap:.5rem;justify-content:center;margin-top:1.2rem;max-width:520px}}
    .wlc-chip{{background:#0f0f0f;border:1px solid #222;border-radius:20px;padding:.4rem .9rem;font-size:.78rem;color:#888;cursor:pointer;transition:all .15s}}
    .wlc-chip:hover{{background:#1a1a1a;border-color:#333;color:#ccc}}

    /* ── Message bubbles ── */
    .msg-row{{display:flex;gap:.65rem;max-width:720px;width:100%}}
    .msg-row.user{{align-self:flex-end;flex-direction:row-reverse}}
    .msg-row.assistant,.msg-row.error{{align-self:flex-start}}
    .msg-av{{width:28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:.75rem;flex-shrink:0;margin-top:2px}}
    .msg-av.user-av{{background:#3a3a3a;color:#aaa;font-weight:700;font-size:.7rem}}
    .msg-av.ai-av{{background:linear-gradient(135deg,#6366f1,#8b5cf6);font-size:.85rem}}
    .msg-body{{display:flex;flex-direction:column;gap:.25rem;max-width:calc(100% - 36px)}}
    .msg-bubble{{padding:.65rem .9rem;border-radius:12px;line-height:1.6;white-space:pre-wrap;word-break:break-word;font-size:.88rem}}
    .msg-row.user .msg-bubble{{background:#1a1a2e;border:1px solid #2a2a50;color:#d0d0f0;border-radius:12px 12px 2px 12px}}
    .msg-row.assistant .msg-bubble{{background:#111;border:1px solid #1c1c1c;color:#d8d8d8;border-radius:2px 12px 12px 12px}}
    .msg-row.error .msg-bubble{{background:#1a0a0a;border:1px solid #3d1a1a;color:#f87171;border-radius:12px}}
    .msg-meta{{font-size:.68rem;color:#3a3a3a;padding:0 .2rem}}
    .tool-info{{font-size:.72rem;color:#444;margin-top:.2rem;padding:0 .2rem}}
    .open-btn{{display:inline-block;margin-top:.4rem;margin-right:.3rem;background:#1a1a2e;color:#818cf8;border:1px solid #2a2a50;border-radius:6px;padding:.28rem .75rem;font-size:.78rem;cursor:pointer;text-decoration:none}}
    .open-btn:hover{{background:#2a2a50;color:#a5b4fc}}
    .dl-btn{{display:inline-block;margin-top:.4rem;margin-right:.3rem;background:#0f1f0f;color:#4ade80;border:1px solid #1a3a1a;border-radius:6px;padding:.28rem .75rem;font-size:.78rem;cursor:pointer;text-decoration:none}}
    .dl-btn:hover{{background:#1a3a1a;color:#86efac}}
    .user-img{{max-width:220px;max-height:160px;border-radius:8px;display:block;margin-top:.4rem}}

    /* ── Typing ── */
    .typing-bubble{{background:#111;border:1px solid #1c1c1c;border-radius:2px 12px 12px 12px;padding:.6rem .9rem;display:flex;gap:4px;align-items:center}}
    .dot{{width:6px;height:6px;background:#444;border-radius:50%;animation:blink 1.2s infinite}}
    .dot:nth-child(2){{animation-delay:.25s}}.dot:nth-child(3){{animation-delay:.5s}}
    @keyframes blink{{0%,80%,100%{{opacity:.25}}40%{{opacity:1}}}}

    /* ── Attach bar ── */
    .attach-bar{{background:#000;padding:.3rem 1rem;display:flex;align-items:center;gap:.5rem;font-size:.78rem;color:#555}}
    .attach-bar input[type=file]{{display:none}}
    .attach-label{{cursor:pointer;background:#0f0f0f;border:1px solid #1c1c1c;border-radius:6px;padding:.22rem .65rem;color:#666;font-size:.75rem;transition:all .12s}}
    .attach-label:hover{{background:#151515;color:#aaa;border-color:#2a2a2a}}
    .file-badge{{background:#0d1a2e;color:#60a5fa;border-radius:4px;padding:1px 7px;font-size:.72rem}}
    .img-preview{{height:36px;border-radius:4px;vertical-align:middle;margin-right:4px}}

    /* ── Input area ── */
    #input-area{{padding:.75rem 1rem 1rem;background:#000;flex-shrink:0}}
    .input-wrap{{position:relative;background:#0d0d0d;border:1px solid #1c1c1c;border-radius:12px;display:flex;align-items:flex-end;transition:border-color .15s;padding:.4rem .4rem .4rem .75rem}}
    .input-wrap:focus-within{{border-color:#2a2a2a}}
    #input{{flex:1;background:transparent;border:none;outline:none;color:#e0e0e0;font-size:.9rem;resize:none;line-height:1.5;max-height:140px;padding:.35rem 0;font-family:inherit}}
    #input::placeholder{{color:#333}}
    #send{{background:#6366f1;color:#fff;border:none;border-radius:8px;width:36px;height:36px;cursor:pointer;display:flex;align-items:center;justify-content:center;flex-shrink:0;transition:background .15s;align-self:flex-end;margin-bottom:0}}
    #send:hover{{background:#4f46e5}}
    #send:disabled{{background:#1a1a1a;color:#333;cursor:not-allowed}}
    .input-hint{{font-size:.68rem;color:#2a2a2a;text-align:center;margin-top:.35rem}}

    /* ── Config modal ── */
    .cfg-overlay{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.75);z-index:1000;align-items:center;justify-content:center}}
    .cfg-overlay.open{{display:flex}}
    .cfg-modal{{background:#0d0d0d;border:1px solid #1c1c1c;border-radius:12px;width:500px;max-width:calc(100vw - 2rem);max-height:calc(100vh - 4rem);overflow-y:auto;display:flex;flex-direction:column;box-shadow:0 24px 64px rgba(0,0,0,.8)}}
    .cfg-hd{{padding:1rem 1.2rem;border-bottom:1px solid #1c1c1c;display:flex;align-items:center;justify-content:space-between}}
    .cfg-hd h2{{font-size:.9rem;font-weight:700;color:#e0e0e0;margin:0}}
    .cfg-x{{background:none;border:none;color:#444;font-size:1rem;cursor:pointer;padding:.2rem .5rem;border-radius:4px}}
    .cfg-x:hover{{color:#aaa;background:#1a1a1a}}
    .cfg-body{{padding:1.1rem 1.2rem;display:flex;flex-direction:column;gap:1rem}}
    .cfg-sec{{font-size:.65rem;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:#444;margin-bottom:.45rem;padding-bottom:.25rem;border-bottom:1px solid #1a1a1a}}
    .cfg-row{{display:flex;flex-direction:column;gap:.2rem;margin-bottom:.5rem}}
    .cfg-row label{{font-size:.75rem;color:#555}}
    .cfg-row input,.cfg-row select{{background:#060606;border:1px solid #1c1c1c;border-radius:6px;padding:.4rem .7rem;color:#d0d0d0;font-size:.82rem;outline:none;width:100%;transition:border-color .15s}}
    .cfg-row input:focus,.cfg-row select:focus{{border-color:#6366f1}}
    .cfg-row.chk{{flex-direction:row;align-items:center;gap:.5rem}}
    .cfg-row.chk label{{font-size:.82rem;color:#888;margin:0;cursor:pointer}}
    .cfg-row.chk input{{width:auto}}
    .cfg-ft{{padding:.8rem 1.2rem;border-top:1px solid #1c1c1c;display:flex;justify-content:flex-end;gap:.5rem}}
    .cfg-cancel{{background:#111;color:#888;border:1px solid #222;border-radius:6px;padding:.4rem .9rem;cursor:pointer;font-size:.82rem}}
    .cfg-cancel:hover{{background:#1a1a1a;color:#ccc}}
    .cfg-save{{background:#6366f1;color:#fff;border:none;border-radius:6px;padding:.4rem 1.1rem;cursor:pointer;font-size:.82rem;font-weight:600}}
    .cfg-save:hover:not(:disabled){{background:#4f46e5}}
    .cfg-save:disabled{{opacity:.4;cursor:not-allowed}}
    .cfg-ok{{background:#0a1a0a;border:1px solid #1a3a1a;color:#4ade80;border-radius:6px;padding:.4rem .8rem;font-size:.78rem;margin:.4rem 1.2rem 0}}
    .cfg-err{{background:#1a0a0a;border:1px solid #3d1a1a;color:#f87171;border-radius:6px;padding:.4rem .8rem;font-size:.78rem;margin:.4rem 1.2rem 0}}

    a{{color:#6366f1;text-decoration:none}} a:hover{{text-decoration:underline}}
    select option{{background:#0d0d0d}}
  </style>
</head>
<body>

  <!-- ── Sidebar ─────────────────────────────────────────────────────── -->
  <aside id="sidebar">
    <div class="sb-brand">
      <div class="sb-logo">🤖</div>
      <div>
        <div class="sb-brand-name">CF AI</div>
        <div class="sb-brand-sub">{cfg.odoo_db}</div>
      </div>
    </div>

    <button class="sb-new" onclick="newSession()">
      <span>＋</span> New Chat <kbd>⌘N</kbd>
    </button>

    <div class="sb-section">Recent</div>
    <div id="sb-history"></div>

    <div class="sb-bottom">
      <a class="sb-link" href="/tools" target="_blank">🔧 Tools</a>
      <a class="sb-link" href="/health" target="_blank">💚 Health</a>
      {'<button class="sb-link" onclick="openConfig()">⚙ Settings</button>' if is_admin else ''}
      <div class="sb-avatar">
        <div class="sb-av-circle">{initials}</div>
        <div class="sb-av-name">{username}</div>
      </div>
    </div>
  </aside>

  <!-- ── Main ────────────────────────────────────────────────────────── -->
  <div id="main">
    <div id="topbar">
      <button class="tb-ham" onclick="toggleSidebar()" title="Toggle sidebar">☰</button>
      <span id="tb-title">New Chat</span>
      <span class="tb-badge" id="tb-msgcount" style="display:none">0 msgs</span>
      <a class="tb-link" href="/mcp" target="_blank">MCP</a>
      <button class="tb-new" onclick="newSession()">＋ New</button>
    </div>

    <div id="messages">
      <div id="welcome">
        <div class="wlc-icon">🤖</div>
        <h2>What can I help with?</h2>
        <p>Ask anything about your Odoo data — search records, run reports, or operate Odoo using natural language.</p>
        <div class="wlc-chips">
          <button class="wlc-chip" onclick="useChip('How many sale orders are in draft state?')">📊 Sale orders in draft</button>
          <button class="wlc-chip" onclick="useChip('Show me the top 10 customers by name')">👥 Top 10 customers</button>
          <button class="wlc-chip" onclick="useChip('List all open GitHub issues')">🐙 Open GitHub issues</button>
          <button class="wlc-chip" onclick="useChip('Total sales grouped by customer')">💰 Sales by customer</button>
          <button class="wlc-chip" onclick="useChip('Show all products with stock below 5')">📦 Low stock products</button>
        </div>
      </div>
    </div>

    <div class="attach-bar">
      <label class="attach-label" for="fileInput">📎 Attach</label>
      <input type="file" id="fileInput" accept=".csv,.xlsx,.xls,image/*" onchange="attachFile(this)">
      <span id="fileBadge"></span>
    </div>

    <div id="input-area">
      <div class="input-wrap">
        <textarea id="input" rows="1" placeholder="Ask anything about your Odoo data…"></textarea>
        <button id="send" onclick="sendMessage()" title="Send (Enter)">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <line x1="22" y1="2" x2="11" y2="13"></line>
            <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
          </svg>
        </button>
      </div>
      <div class="input-hint">Enter to send · Shift+Enter for new line</div>
    </div>
  </div>

<script>
  let sessionId    = null;
  let sessionList  = [];   // {{id, title, msgCount}}
  let attachedFile  = null;
  let attachedImage = null;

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
        document.getElementById('input').placeholder = 'Describe this image or ask a question about it…';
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
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{file_b64: b64, file_name: file.name, file_mime: file.type}})
      }});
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
    document.getElementById('input').placeholder = 'Ask anything, or attach a CSV/Excel file to import…';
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
  }}

  function renderHistory() {{
    const el = document.getElementById('sb-history');
    el.innerHTML = '';
    sessionList.forEach(s => {{
      const item = document.createElement('div');
      item.className = 'sb-item' + (s.id === sessionId ? ' active' : '');
      item.dataset.id = s.id;
      item.innerHTML = '<span class="sb-item-icon">💬</span>'
        + '<span class="sb-item-name">' + escHtml(s.title || s.id) + '</span>';
      item.onclick = () => switchSession(s.id);
      el.appendChild(item);
    }});
  }}

  function setActiveHistoryItem(id) {{
    document.querySelectorAll('.sb-item').forEach(el => {{
      el.classList.toggle('active', el.dataset.id === String(id));
    }});
  }}

  function switchSession(id) {{
    const s = sessionList.find(x => x.id === id);
    if (!s) return;
    sessionId = id;
    document.getElementById('tb-title').textContent = s.title || id;
    updateMsgCount(s.msgCount || 0);
    setActiveHistoryItem(id);
    // Cannot reload old messages (server doesn't expose session history yet)
    // Just navigate the sidebar state — messages div reflects current convo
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
    const msg   = input.value.trim();
    if (!msg) return;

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
      clearFile();
    }} else if (attachedFile) {{
      const fc = attachedFile;
      userDisplay = msg + '\\n📄 ' + fc.filename + ' (' + fc.total + ' rows)';
      const headerLine = '| ' + fc.headers.join(' | ') + ' |';
      const sepLine    = '|' + fc.headers.map(() => '---').join('|') + '|';
      const dataLines  = fc.rows.slice(0, 200).map(r => '| ' + r.join(' | ') + ' |');
      const table      = [headerLine, sepLine, ...dataLines].join('\\n');
      payload.message  = msg + '\\n\\n[Attached: **' + fc.filename + '** — ' + fc.total + ' rows]\\n\\n' + table
        + (fc.total > 200 ? '\\n*(... ' + (fc.total-200) + ' more rows)*' : '')
        + '\\n\\nPlease process this file according to my request above.';
      clearFile();
    }}

    msgCount++;
    appendMessage('user', userDisplay, '', [], [], userImageUrl);
    const typing = appendTyping();
    document.getElementById('send').disabled = true;

    try {{
      const res  = await fetch('/chat/session', {{
        method:  'POST',
        headers: {{'Content-Type': 'application/json'}},
        body:    JSON.stringify(payload)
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
        const toolsUsed = (data.tool_calls_made || []).map(t => t.tool).join(', ');
        const extra     = toolsUsed ? '🔧 ' + toolsUsed : '';
        appendMessage('assistant', content, extra, openLinks, exports);

        document.getElementById('tb-title').textContent = title;
        updateMsgCount(msgCount);
        addToHistory(sessionId, title, msgCount);
      }}
    }} catch(e) {{
      typing.remove();
      appendMessage('error', '⚠️ Network error: ' + e.message, '', [], []);
    }}

    document.getElementById('send').disabled = false;
    input.focus();
  }}

  // ── Render message ─────────────────────────────────────────────────────────
  function appendMessage(role, text, extra, openLinks, exports, imageUrl) {{
    const row = document.createElement('div');
    row.className = 'msg-row ' + (role === 'user' ? 'user' : role === 'error' ? 'error' : 'assistant');

    const av = document.createElement('div');
    av.className = 'msg-av ' + (role === 'user' ? 'user-av' : 'ai-av');
    av.textContent = role === 'user' ? '{initials}' : '🤖';

    const body   = document.createElement('div');
    body.className = 'msg-body';

    const bubble = document.createElement('div');
    bubble.className = 'msg-bubble';

    text.split('\\n').forEach((line, i) => {{
      if (i > 0) bubble.appendChild(document.createElement('br'));
      bubble.appendChild(document.createTextNode(line));
    }});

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
    av.textContent = '🤖';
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
    document.getElementById('tb-title').textContent = 'New Chat';
    updateMsgCount(0);
    setActiveHistoryItem(null);
    const msgs = document.getElementById('messages');
    msgs.innerHTML = '';
    const welcome = document.createElement('div');
    welcome.id = 'welcome';
    welcome.innerHTML = `
      <div class="wlc-icon">🤖</div>
      <h2>What can I help with?</h2>
      <p>Ask anything about your Odoo data — search records, run reports, or operate Odoo using natural language.</p>
      <div class="wlc-chips">
        <button class="wlc-chip" onclick="useChip('How many sale orders are in draft state?')">📊 Sale orders in draft</button>
        <button class="wlc-chip" onclick="useChip('Show me the top 10 customers by name')">👥 Top 10 customers</button>
        <button class="wlc-chip" onclick="useChip('List all open GitHub issues')">🐙 Open GitHub issues</button>
        <button class="wlc-chip" onclick="useChip('Total sales grouped by customer')">💰 Sales by customer</button>
        <button class="wlc-chip" onclick="useChip('Show all products with stock below 5')">📦 Low stock products</button>
      </div>`;
    msgs.appendChild(welcome);
  }}

  document.getElementById('input').addEventListener('keydown', e => {{
    if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); sendMessage(); }}
  }});
  document.getElementById('input').addEventListener('input', function() {{
    this.style.height = 'auto';
    this.style.height = Math.min(this.scrollHeight, 140) + 'px';
  }});

  // ── Config modal ───────────────────────────────────────────────────────────
  function openConfig() {{
    document.getElementById('cfgOverlay').classList.add('open');
    document.getElementById('cfgMsg').innerHTML = '';
    fetch('/admin/config')
      .then(r => r.json())
      .then(d => {{
        document.getElementById('cOdooUrl').value    = d.ODOO_URL          || '';
        document.getElementById('cOdooDb').value     = d.ODOO_DB           || '';
        document.getElementById('cOdooUser').value   = d.ODOO_USER         || '';
        document.getElementById('cOdooPass').value   = d.ODOO_PASSWORD     || '';
        document.getElementById('cDsKey').value      = d.DEEPSEEK_API_KEY  || '';
        document.getElementById('cDsModel').value    = d.DEEPSEEK_MODEL    || 'deepseek-chat';
        document.getElementById('cDsBase').value     = d.DEEPSEEK_API_BASE || '';
        document.getElementById('cMaxIter').value    = d.MAX_ITERATIONS    || '15';
        document.getElementById('cMutations').checked = d.ALLOW_MUTATIONS === 'true';
        document.getElementById('cGhToken').value    = d.GITHUB_TOKEN      || '';
        document.getElementById('cGitName').value    = d.GIT_USER_NAME     || '';
        document.getElementById('cGitEmail').value   = d.GIT_USER_EMAIL    || '';
      }})
      .catch(e => showCfgMsg('err', 'Failed to load config: ' + e.message));
  }}

  function closeConfig() {{
    document.getElementById('cfgOverlay').classList.remove('open');
  }}

  async function saveConfig() {{
    const btn = document.getElementById('cfgSaveBtn');
    btn.disabled = true; btn.textContent = 'Saving…';
    const payload = {{
      ODOO_URL:          document.getElementById('cOdooUrl').value.trim(),
      ODOO_DB:           document.getElementById('cOdooDb').value.trim(),
      ODOO_USER:         document.getElementById('cOdooUser').value.trim(),
      ODOO_PASSWORD:     document.getElementById('cOdooPass').value,
      DEEPSEEK_API_KEY:  document.getElementById('cDsKey').value,
      DEEPSEEK_MODEL:    document.getElementById('cDsModel').value,
      DEEPSEEK_API_BASE: document.getElementById('cDsBase').value.trim(),
      MAX_ITERATIONS:    document.getElementById('cMaxIter').value,
      ALLOW_MUTATIONS:   document.getElementById('cMutations').checked ? 'true' : 'false',
      GITHUB_TOKEN:      document.getElementById('cGhToken').value,
      GIT_USER_NAME:     document.getElementById('cGitName').value.trim(),
      GIT_USER_EMAIL:    document.getElementById('cGitEmail').value.trim(),
    }};
    try {{
      const res  = await fetch('/admin/config/save', {{
        method:  'POST',
        headers: {{'Content-Type': 'application/json'}},
        body:    JSON.stringify(payload),
      }});
      const data = await res.json();
      if (data.error) showCfgMsg('err', '⚠ ' + data.error);
      else            showCfgMsg('ok',  '✓ Saved and applied — no restart needed.');
    }} catch(e) {{
      showCfgMsg('err', '⚠ Network error: ' + e.message);
    }} finally {{
      btn.disabled = false; btn.textContent = 'Save & Apply';
    }}
  }}

  function showCfgMsg(type, text) {{
    const el = document.getElementById('cfgMsg');
    el.innerHTML = '<div class="cfg-' + type + '">' + text + '</div>';
    if (type === 'ok') setTimeout(() => {{ el.innerHTML = ''; }}, 4000);
  }}

  document.addEventListener('keydown', e => {{ if (e.key === 'Escape') closeConfig(); }});
</script>

<!-- ── Config Modal ─────────────────────────────────────────────────────── -->
<div class="cfg-overlay" id="cfgOverlay" onclick="if(event.target===this)closeConfig()">
  <div class="cfg-modal">
    <div class="cfg-hd">
      <h2>⚙ Server Configuration</h2>
      <button class="cfg-x" onclick="closeConfig()">✕</button>
    </div>
    <div id="cfgMsg"></div>
    <div class="cfg-body">

      <div>
        <div class="cfg-sec">🗄 Odoo Connection</div>
        <div class="cfg-row"><label>URL</label>
          <input id="cOdooUrl" type="url" placeholder="https://myodoo.example.com"/></div>
        <div class="cfg-row"><label>Database</label>
          <input id="cOdooDb" type="text" placeholder="mydb"/></div>
        <div class="cfg-row"><label>Username</label>
          <input id="cOdooUser" type="text" placeholder="admin" autocomplete="username"/></div>
        <div class="cfg-row"><label>Password</label>
          <input id="cOdooPass" type="password" placeholder="leave *** to keep current" autocomplete="current-password"/></div>
      </div>

      <div>
        <div class="cfg-sec">🤖 AI / DeepSeek</div>
        <div class="cfg-row"><label>API Key</label>
          <input id="cDsKey" type="password" placeholder="sk-… (leave *** to keep current)" autocomplete="off"/></div>
        <div class="cfg-row"><label>Model</label>
          <select id="cDsModel">
            <option value="deepseek-chat">deepseek-chat</option>
            <option value="deepseek-reasoner">deepseek-reasoner</option>
            <option value="gpt-4o">gpt-4o</option>
            <option value="gpt-4-turbo">gpt-4-turbo</option>
          </select>
        </div>
        <div class="cfg-row"><label>API Base URL</label>
          <input id="cDsBase" type="url" placeholder="https://api.deepseek.com"/></div>
        <div class="cfg-row"><label>Max Iterations</label>
          <input id="cMaxIter" type="number" min="1" max="50" placeholder="15"/></div>
        <div class="cfg-row chk">
          <input id="cMutations" type="checkbox"/>
          <label for="cMutations">Allow Write / Create / Delete (mutations)</label>
        </div>
      </div>

      <div>
        <div class="cfg-sec">🐙 GitHub / Git</div>
        <div class="cfg-row"><label>GitHub Token</label>
          <input id="cGhToken" type="password" placeholder="ghp_… (leave *** to keep current)" autocomplete="off"/></div>
        <div class="cfg-row"><label>Git User Name</label>
          <input id="cGitName" type="text" placeholder="RishabhRajHRMS"/></div>
        <div class="cfg-row"><label>Git Email</label>
          <input id="cGitEmail" type="email" placeholder="you@example.com"/></div>
      </div>

    </div>
    <div class="cfg-ft">
      <button class="cfg-cancel" onclick="closeConfig()">Cancel</button>
      <button class="cfg-save" id="cfgSaveBtn" onclick="saveConfig()">Save &amp; Apply</button>
    </div>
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
    except Exception as e:
        _log.exception("Chat error")
        return jsonify({"error": str(e)}), 500

    return jsonify(result)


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
    body       = request.get_json(silent=True) or {}
    message    = (body.get("message") or "").strip()
    session_id = body.get("session_id") or _new_session_id()
    image_b64  = body.get("image_b64", "")
    image_mime = body.get("image_mime", "image/jpeg")

    if not message:
        return jsonify({"error": "message is required"}), 400

    history = _sessions.setdefault(session_id, [])

    if image_b64:
        # deepseek-chat is text-only; note the image but only pass the text
        import base64 as _b64
        raw = _b64.b64decode(image_b64)
        size_kb = round(len(raw) / 1024, 1)
        user_content = (
            f"{message}\n\n"
            f"[Note: The user also attached an image ({image_mime}, {size_kb} KB) "
            f"but the current model ({cfg.deepseek_model}) does not support image analysis. "
            f"Please answer based on the text above only, and let the user know that "
            f"image analysis is not available with this model.]"
        )
    else:
        user_content = message

    history.append({"role": "user", "content": user_content})

    try:
        agent  = make_agent()
        result = agent.chat(history)
    except Exception as e:
        _log.exception("Chat session error")
        return jsonify({"error": str(e)}), 500

    history.append({"role": "assistant", "content": result["content"]})

    tool_calls = result.get("tool_calls_made") or []

    # Top-level open_record buttons
    open_records = [
        tc["result"] for tc in tool_calls
        if tc.get("tool") == "odoo_open_record"
        and isinstance(tc.get("result"), dict) and tc["result"].get("url")
    ]

    # Top-level export downloads
    exports = [
        tc["result"] for tc in tool_calls
        if tc.get("tool") == "export_to_csv"
        and isinstance(tc.get("result"), dict) and tc["result"].get("content_b64")
    ]

    result["session_id"]     = session_id
    result["history_length"] = len(history)
    result["open_records"]   = open_records
    result["exports"]        = exports
    return jsonify(result)


@app.delete("/chat/session/<session_id>")
@login_required
def clear_session(session_id: str):
    _sessions.pop(session_id, None)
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

        headers = all_rows[0]
        rows    = all_rows[1:]
        return jsonify({
            "headers":  headers,
            "rows":     rows[:500],
            "total":    len(rows),
            "filename": body.get("file_name", "file"),
        })
    except Exception as e:
        _log.exception("File parse error")
        return jsonify({"error": f"Failed to parse file: {e}"}), 500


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

    app.run(host=cfg.host, port=cfg.port, debug=False)


if __name__ == "__main__":
    # Allow running as: python server.py
    # Adjust sys.path so relative imports work
    sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
    from odoo_universal_mcp.config import cfg
    from odoo_universal_mcp.odoo_client import OdooClient
    from odoo_universal_mcp.agent import DeepSeekAgent
    from odoo_universal_mcp.tools import TOOL_DEFINITIONS, execute_tool
    main()
