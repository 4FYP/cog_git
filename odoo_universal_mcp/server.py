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
import xmlrpc.client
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


@app.errorhandler(Exception)
def _handle_any_exception(e):
    """Catch-all: ensure every unhandled exception returns JSON, never HTML."""
    _log.exception("Unhandled exception in request %s %s", request.method, request.path)
    return Response(
        json.dumps({"error": str(e), "type": type(e).__name__}),
        status=500,
        content_type="application/json; charset=utf-8",
    )


@app.errorhandler(404)
def _handle_404(e):
    if request.path.startswith(("/chat", "/connect", "/mcp", "/v1", "/file", "/health", "/tools")):
        return jsonify({"error": "Not found"}), 404
    return Response(str(e), status=404, content_type="text/plain")


# ── shared singletons ─────────────────────────────────────────────────────────
_odoo: OdooClient | None = None

# ── Persistent chat history ───────────────────────────────────────────────────
# Structure: {username: {session_id: {title, messages, updated_at}}}
_HISTORY_FILE = Path(__file__).parent.parent / ".chat_history.json"

def _load_history() -> dict:
    try:
        if _HISTORY_FILE.exists():
            return json.loads(_HISTORY_FILE.read_text())
    except Exception:
        pass
    return {}

def _save_history(store: dict) -> None:
    try:
        _HISTORY_FILE.write_text(json.dumps(store, ensure_ascii=False))
    except Exception as e:
        _log.warning("Failed to save chat history: %s", e)

# Load on startup
_chat_store: dict = _load_history()   # {username: {session_id: {title, messages, updated_at}}}

# In-memory session store: {session_id: [messages]}  (kept for /chat legacy endpoint)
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
    """General-purpose agent — used for health checks and the legacy /chat endpoint."""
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
        system_prompt=cfg.system_prompt,
        use_tools=profile['use_tools'],
    )
    return agent, task_type, profile['label']


# ─────────────────────────── /login  /logout  /admin ─────────────────────────

_CARD_CSS = """
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;
          background:#000;color:#e0e0e0;display:flex;align-items:center;
          justify-content:center;min-height:100vh}}
    .card{{background:#0d0d0d;border:1px solid #1c1c1c;border-radius:14px;
           padding:2.5rem 2rem;width:100%;max-width:400px;box-shadow:0 24px 64px rgba(0,0,0,.6)}}
    .logo{{width:48px;height:48px;background:linear-gradient(135deg,#6366f1,#8b5cf6);
           border-radius:14px;display:flex;align-items:center;justify-content:center;
           font-size:1.5rem;margin:0 auto 1.2rem}}
    h1{{font-size:1.25rem;font-weight:700;color:#fff;text-align:center;margin-bottom:.3rem}}
    .sub{{color:#444;font-size:.82rem;text-align:center;margin-bottom:1.8rem;line-height:1.5}}
    .sub strong{{color:#6366f1}}
    label{{display:block;font-size:.78rem;color:#555;margin-bottom:.3rem;margin-top:.9rem}}
    input{{width:100%;background:#060606;border:1px solid #1c1c1c;border-radius:8px;
           padding:.6rem .85rem;color:#e0e0e0;font-size:.92rem;outline:none;
           transition:border-color .15s}}
    input:focus{{border-color:#6366f1}}
    .btn{{width:100%;background:#6366f1;color:#fff;border:none;border-radius:8px;
          padding:.72rem;font-size:.95rem;cursor:pointer;font-weight:600;margin-top:1.4rem;
          transition:background .15s}}
    .btn:hover{{background:#4f46e5}}
    .error{{background:#1a0808;border:1px solid #3d1a1a;color:#f87171;
            border-radius:7px;padding:.55rem .85rem;margin-bottom:.8rem;font-size:.82rem;line-height:1.4}}
    .back{{display:block;text-align:center;margin-top:1.1rem;font-size:.78rem;
           color:#333;text-decoration:none;transition:color .12s}}
    .back:hover{{color:#888}}
    .step-badge{{display:flex;align-items:center;justify-content:center;gap:.4rem;margin-bottom:1.6rem}}
    .step{{width:26px;height:4px;border-radius:2px;background:#1c1c1c}}
    .step.active{{background:#6366f1}}
    .step.done{{background:#4ade80}}"""

_SETUP_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>CF AI — Connect to Odoo</title>
  <style>{css}</style>
</head>
<body>
  <div class="card">
    <div class="logo">🤖</div>
    <div class="step-badge"><div class="step active"></div><div class="step"></div></div>
    <h1>Connect to Odoo</h1>
    <p class="sub">Enter your Odoo server details to get started</p>
    {{error}}
    <form method="POST" action="/setup">
      <label>Odoo Server URL</label>
      <input type="url" name="odoo_url" value="{{odoo_url}}"
             placeholder="https://mycompany.odoo.com" autofocus required>
      <label>Database Name</label>
      <input type="text" name="odoo_db" value="{{odoo_db}}" placeholder="mydb" required>
      <button class="btn" type="submit">Continue →</button>
    </form>
  </div>
</body>
</html>""".format(css=_CARD_CSS)

_LOGIN_HTML = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>CF AI — Sign In</title>
  <style>{css}</style>
</head>
<body>
  <div class="card">
    <div class="logo">🤖</div>
    <div class="step-badge"><div class="step done"></div><div class="step active"></div></div>
    <h1>Sign In</h1>
    <p class="sub">Authenticating against <strong>{{db_name}}</strong></p>
    {{error}}
    <form method="POST" action="/login">
      <label>Email / Username</label>
      <input type="text" name="email" autofocus autocomplete="username" required
             placeholder="admin@example.com">
      <label>Password</label>
      <input type="password" name="password" autocomplete="current-password"
             required placeholder="••••••••">
      <button class="btn" type="submit">Sign In</button>
    </form>
    <a class="back" href="/setup">← Change database</a>
  </div>
</body>
</html>""".format(css=_CARD_CSS)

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


@app.get("/login")
def login_page():
    if session.get("username") and not request.args.get("next"):
        return redirect("/chat")
    if not session.get("setup_db"):
        return redirect("/setup")
    return Response(_LOGIN_HTML.format(
        db_name=session["setup_db"],
        odoo_url=session["setup_url"],
        error="",
    ), content_type="text/html")


@app.post("/login")
def login_post():
    email    = request.form.get("email", "").strip()
    password = request.form.get("password", "")
    url      = session.get("setup_url", cfg.odoo_url or "").rstrip("/")
    db       = session.get("setup_db",  cfg.odoo_db  or "")

    def _err(msg):
        return Response(_LOGIN_HTML.format(
            db_name=db, odoo_url=url,
            error=f'<div class="error">{msg}</div>',
        ), content_type="text/html", status=401)

    if not email or not password:
        return _err("Please enter your email and password.")

    try:
        common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common", allow_none=True)
        uid = common.authenticate(db, email, password, {})
    except Exception as e:
        _log.warning("Odoo connect error: %s", e)
        return _err(f"Cannot reach Odoo server: {e}")

    if not uid:
        return _err(f"Invalid email or password for database <strong>{db}</strong>.")

    try:
        models = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/object", allow_none=True)
        is_admin = models.execute_kw(db, uid, password, "res.users", "has_group", ["base.group_system"])
        role = "admin" if is_admin else "user"
    except Exception:
        role = "user"

    session["username"] = email
    session["role"]     = role
    session["uid"]      = uid
    session["odoo_url"] = url
    session["odoo_db"]  = db
    session.permanent   = True
    _log.info("Odoo login: %s uid=%s role=%s db=%s", email, uid, role, db)
    return redirect(request.args.get("next") or "/chat")


@app.get("/logout")
def logout():
    user = session.pop("username", None)
    for k in ("role", "uid", "odoo_url", "odoo_db", "setup_url", "setup_db"):
        session.pop(k, None)
    if user:
        _log.info("Logout: %s", user)
    return redirect("/setup")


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


# ─────────────────────────────── /chat ───────────────────────────────────────

def _env_file_path() -> Path:
    return Path(__file__).parent / ".env"


def _update_env_and_reload(updates: dict):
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
        if not v or v == "***": continue
        if   k == "ODOO_URL":      cfg.odoo_url = v;      odoo_changed = True
        elif k == "ODOO_DB":       cfg.odoo_db = v;       odoo_changed = True
        elif k == "ODOO_USER":     cfg.odoo_user = v;     odoo_changed = True
        elif k == "ODOO_PASSWORD": cfg.odoo_password = v; odoo_changed = True
    if odoo_changed:
        _odoo = None


@app.get("/admin/config")
@login_required
@require_role("admin")
def admin_config_get():
    def m(v): return "***" if v else ""
    return jsonify({
        "ODOO_URL": cfg.odoo_url, "ODOO_DB": cfg.odoo_db,
        "ODOO_USER": cfg.odoo_user, "ODOO_PASSWORD": m(cfg.odoo_password),
    })


@app.post("/admin/config/save")
@login_required
@require_role("admin")
def admin_config_save():
    body = request.get_json(silent=True) or {}
    try:
        _update_env_and_reload(body)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/connect/status")
@login_required
def connect_status():
    """Return whether the current session has an active Odoo connection."""
    return jsonify({
        "connected": bool(session.get("conn_url")),
        "url":  session.get("conn_url", ""),
        "db":   session.get("conn_db", ""),
        "user": session.get("conn_user", ""),
    })


@app.post("/connect/save")
@login_required
def connect_save():
    """Verify credentials against Odoo and store connection in session."""
    body     = request.get_json(silent=True) or {}
    url      = (body.get("url")      or "").rstrip("/")
    db       = (body.get("db")       or "").strip()
    username = (body.get("username") or "").strip()
    password = body.get("password")  or ""
    if not all([url, db, username, password]):
        return jsonify({"error": "All fields are required"}), 400
    try:
        common = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common", allow_none=True)
        uid    = common.authenticate(db, username, password, {})
    except Exception as e:
        return jsonify({"error": f"Cannot reach Odoo: {e}"}), 400
    if not uid:
        return jsonify({"error": "Invalid username or password for this database."}), 401
    session["conn_url"]      = url
    session["conn_db"]       = db
    session["conn_user"]     = username
    session["conn_password"] = password
    session["conn_uid"]      = uid
    _log.info("Session connection set: %s @ %s (%s)", username, url, db)
    return jsonify({"ok": True, "uid": uid})


@app.post("/connect/test")
@login_required
def connect_test():
    """Test if an Odoo URL+DB is reachable (no credentials needed)."""
    body = request.get_json(silent=True) or {}
    url  = (body.get("url") or "").rstrip("/")
    db   = (body.get("db") or "").strip()
    if not url or not db:
        return jsonify({"error": "URL and database are required"}), 400
    try:
        common  = xmlrpc.client.ServerProxy(f"{url}/xmlrpc/2/common", allow_none=True)
        version = common.version()
        return jsonify({"ok": True, "version": version.get("server_version", "")})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.get("/chat")
@login_required
def chat_ui():
    """Browser chat UI — DearERP-style dark interface."""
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
    body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;background:#fff;color:#111;height:100vh;display:flex;overflow:hidden}}
    #sidebar{{width:240px;min-width:240px;background:#f8f9fa;border-right:1px solid #e5e7eb;display:flex;flex-direction:column;height:100vh;transition:transform .2s}}
    #sidebar.collapsed{{transform:translateX(-240px);position:absolute;z-index:200}}
    .sb-brand{{padding:1rem 1rem .75rem;display:flex;align-items:center;gap:.6rem;border-bottom:1px solid #e5e7eb}}
    .sb-logo{{width:28px;height:28px;background:linear-gradient(135deg,#6366f1,#8b5cf6);border-radius:8px;display:flex;align-items:center;justify-content:center;font-size:.9rem;flex-shrink:0}}
    .sb-brand-name{{font-size:.9rem;font-weight:700;color:#111}}
    .sb-brand-sub{{font-size:.68rem;color:#9ca3af;margin-top:1px}}
    .sb-new{{margin:10px 10px 0;background:#fff;border:1px solid #e5e7eb;border-radius:8px;color:#374151;font-size:.82rem;padding:.55rem .8rem;cursor:pointer;display:flex;align-items:center;gap:.5rem;transition:background .15s;width:calc(100% - 20px)}}
    .sb-new:hover{{background:#f3f4f6;border-color:#d1d5db;color:#111}}
    .sb-new kbd{{margin-left:auto;background:#f3f4f6;border:1px solid #e5e7eb;border-radius:4px;padding:1px 5px;font-size:.7rem;color:#9ca3af;font-family:inherit}}
    .sb-section{{padding:.6rem 1rem .3rem;font-size:.65rem;font-weight:700;text-transform:uppercase;letter-spacing:.08em;color:#9ca3af}}
    #sb-history{{flex:1;overflow-y:auto;padding:0 8px}}
    #sb-history::-webkit-scrollbar{{width:4px}}
    #sb-history::-webkit-scrollbar-thumb{{background:#e5e7eb;border-radius:2px}}
    .sb-item{{display:flex;align-items:center;gap:.4rem;padding:.5rem .6rem;border-radius:6px;cursor:pointer;font-size:.8rem;color:#6b7280;transition:all .12s;margin-bottom:2px}}
    .sb-item:hover{{background:#f3f4f6;color:#111}}
    .sb-item.active{{background:#ede9fe;color:#4f46e5;border:1px solid #c4b5fd}}
    .sb-item-name{{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .sb-del-btn{{display:none;background:none;border:none;cursor:pointer;color:#9ca3af;font-size:.7rem;padding:0 2px;line-height:1}}
    .sb-del-btn:hover{{color:#ef4444}}
    .sb-item:hover .sb-del-btn{{display:block}}
    .sb-bottom{{border-top:1px solid #e5e7eb;padding:.7rem}}
    .sb-link{{display:flex;align-items:center;gap:.5rem;padding:.4rem .5rem;border-radius:6px;font-size:.78rem;color:#6b7280;cursor:pointer;text-decoration:none;background:none;border:none;width:100%;transition:all .12s}}
    .sb-link:hover{{color:#111;background:#f3f4f6}}
    .sb-avatar{{display:flex;align-items:center;gap:.5rem;padding:.4rem .5rem;margin-top:4px}}
    .sb-av-circle{{width:26px;height:26px;background:#ede9fe;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:.72rem;font-weight:700;color:#4f46e5;flex-shrink:0}}
    .sb-av-name{{font-size:.78rem;color:#6b7280;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    #main{{flex:1;display:flex;flex-direction:column;height:100vh;overflow:hidden;background:#fff}}
    #topbar{{height:44px;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;padding:0 1rem;gap:.6rem;flex-shrink:0;background:#fff}}
    .tb-ham{{background:none;border:none;color:#9ca3af;cursor:pointer;padding:.25rem;border-radius:4px;font-size:1rem;line-height:1}}
    .tb-ham:hover{{color:#111;background:#f3f4f6}}
    #tb-title{{font-size:.85rem;font-weight:600;color:#374151;flex:1;margin-left:.2rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .tb-badge{{background:#f3f4f6;border:1px solid #e5e7eb;color:#6b7280;font-size:.65rem;padding:2px 7px;border-radius:8px}}
    .tb-link{{color:#9ca3af;font-size:.75rem;text-decoration:none;padding:.2rem .4rem;border-radius:4px}}
    .tb-link:hover{{color:#111;background:#f3f4f6}}
    .tb-new{{background:#f3f4f6;border:1px solid #e5e7eb;color:#374151;border-radius:6px;padding:.3rem .7rem;font-size:.75rem;cursor:pointer}}
    .tb-new:hover{{background:#e5e7eb;color:#111}}
    #messages{{flex:1;overflow-y:auto;padding:1.5rem 1rem;display:flex;flex-direction:column;gap:.9rem;background:#fff}}
    #messages::-webkit-scrollbar{{width:4px}}
    #messages::-webkit-scrollbar-thumb{{background:#e5e7eb;border-radius:2px}}
    #welcome{{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:2rem 1rem;text-align:center}}
    .wlc-icon{{width:52px;height:52px;background:linear-gradient(135deg,#6366f1,#8b5cf6);border-radius:16px;display:flex;align-items:center;justify-content:center;font-size:1.6rem;margin:0 auto 1rem}}
    #welcome h2{{font-size:1.4rem;font-weight:700;color:#111;margin-bottom:.4rem}}
    #welcome p{{font-size:.85rem;color:#6b7280;max-width:360px;line-height:1.5}}
    .wlc-chips{{display:flex;flex-wrap:wrap;gap:.5rem;justify-content:center;margin-top:1.2rem;max-width:520px}}
    .wlc-chip{{background:#fff;border:1px solid #e5e7eb;border-radius:20px;padding:.4rem .9rem;font-size:.78rem;color:#374151;cursor:pointer;transition:all .15s}}
    .wlc-chip:hover{{background:#f3f4f6;border-color:#d1d5db;color:#111}}
    .msg-row{{display:flex;gap:.65rem;max-width:720px;width:100%}}
    .msg-row.user{{align-self:flex-end;flex-direction:row-reverse}}
    .msg-row.assistant,.msg-row.error{{align-self:flex-start}}
    .msg-av{{width:28px;height:28px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:.75rem;flex-shrink:0;margin-top:2px}}
    .msg-av.user-av{{background:#e5e7eb;color:#374151;font-weight:700;font-size:.7rem}}
    .msg-av.ai-av{{background:linear-gradient(135deg,#6366f1,#8b5cf6);font-size:.85rem}}
    .msg-body{{display:flex;flex-direction:column;gap:.25rem;max-width:calc(100% - 36px)}}
    .msg-bubble{{padding:.65rem .9rem;border-radius:12px;line-height:1.6;white-space:pre-wrap;word-break:break-word;font-size:.88rem}}
    .msg-row.user .msg-bubble{{background:#6366f1;color:#fff;border-radius:12px 12px 2px 12px}}
    .msg-row.assistant .msg-bubble{{background:#f3f4f6;border:1px solid #e5e7eb;color:#111;border-radius:2px 12px 12px 12px}}
    .msg-row.error .msg-bubble{{background:#fef2f2;border:1px solid #fecaca;color:#dc2626;border-radius:12px}}
    .tool-info{{font-size:.72rem;color:#9ca3af;margin-top:.2rem;padding:0 .2rem}}
    .open-btn{{display:inline-block;margin-top:.4rem;margin-right:.3rem;background:#ede9fe;color:#4f46e5;border:1px solid #c4b5fd;border-radius:6px;padding:.28rem .75rem;font-size:.78rem;cursor:pointer;text-decoration:none}}
    .open-btn:hover{{background:#ddd6fe;color:#3730a3}}
    .dl-btn{{display:inline-block;margin-top:.4rem;margin-right:.3rem;background:#f0fdf4;color:#16a34a;border:1px solid #bbf7d0;border-radius:6px;padding:.28rem .75rem;font-size:.78rem;cursor:pointer;text-decoration:none}}
    .dl-btn:hover{{background:#dcfce7;color:#15803d}}
    .user-img{{max-width:220px;max-height:160px;border-radius:8px;display:block;margin-top:.4rem}}
    .typing-bubble{{background:#f3f4f6;border:1px solid #e5e7eb;border-radius:2px 12px 12px 12px;padding:.6rem .9rem;display:flex;gap:4px;align-items:center}}
    .dot{{width:6px;height:6px;background:#9ca3af;border-radius:50%;animation:blink 1.2s infinite}}
    .dot:nth-child(2){{animation-delay:.25s}}.dot:nth-child(3){{animation-delay:.5s}}
    @keyframes blink{{0%,80%,100%{{opacity:.25}}40%{{opacity:1}}}}
    .attach-bar{{background:#fff;padding:.3rem 1rem;display:flex;align-items:center;gap:.5rem;font-size:.78rem;color:#6b7280;border-top:1px solid #e5e7eb}}
    .attach-bar input[type=file]{{display:none}}
    .attach-label{{cursor:pointer;background:#f3f4f6;border:1px solid #e5e7eb;border-radius:6px;padding:.22rem .65rem;color:#374151;font-size:.75rem;transition:all .12s}}
    .attach-label:hover{{background:#e5e7eb;color:#111}}
    .file-badge{{background:#dbeafe;color:#1d4ed8;border-radius:4px;padding:1px 7px;font-size:.72rem}}
    .img-preview{{height:36px;border-radius:4px;vertical-align:middle;margin-right:4px}}
    #input-area{{padding:.75rem 1rem 1rem;background:#fff;flex-shrink:0}}
    .input-wrap{{position:relative;background:#f9fafb;border:1px solid #e5e7eb;border-radius:12px;display:flex;align-items:flex-end;transition:border-color .15s;padding:.4rem .4rem .4rem .75rem}}
    .input-wrap:focus-within{{border-color:#6366f1}}
    #input{{flex:1;background:transparent;border:none;outline:none;color:#111;font-size:.9rem;resize:none;line-height:1.5;max-height:140px;padding:.35rem 0;font-family:inherit}}
    #input::placeholder{{color:#9ca3af}}
    #send{{background:#6366f1;color:#fff;border:none;border-radius:8px;width:36px;height:36px;cursor:pointer;display:flex;align-items:center;justify-content:center;flex-shrink:0;transition:background .15s;align-self:flex-end}}
    #send:hover{{background:#4f46e5}}
    #send:disabled{{background:#1a1a1a;color:#333;cursor:not-allowed}}
    .input-hint{{font-size:.68rem;color:#2a2a2a;text-align:center;margin-top:.35rem}}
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
    .cfg-row input{{background:#060606;border:1px solid #1c1c1c;border-radius:6px;padding:.4rem .7rem;color:#d0d0d0;font-size:.82rem;outline:none;width:100%;transition:border-color .15s}}
    .cfg-row input:focus{{border-color:#6366f1}}
    .cfg-ft{{padding:.8rem 1.2rem;border-top:1px solid #1c1c1c;display:flex;justify-content:flex-end;gap:.5rem}}
    .cfg-cancel{{background:#111;color:#888;border:1px solid #222;border-radius:6px;padding:.4rem .9rem;cursor:pointer;font-size:.82rem}}
    .cfg-cancel:hover{{background:#1a1a1a;color:#ccc}}
    .cfg-save{{background:#6366f1;color:#fff;border:none;border-radius:6px;padding:.4rem 1.1rem;cursor:pointer;font-size:.82rem;font-weight:600}}
    .cfg-save:hover:not(:disabled){{background:#4f46e5}}
    .cfg-save:disabled{{opacity:.4;cursor:not-allowed}}
    .cfg-ok{{background:#0a1a0a;border:1px solid #1a3a1a;color:#4ade80;border-radius:6px;padding:.4rem .8rem;font-size:.78rem;margin:.4rem 1.2rem 0}}
    .cfg-err{{background:#1a0a0a;border:1px solid #3d1a1a;color:#f87171;border-radius:6px;padding:.4rem .8rem;font-size:.78rem;margin:.4rem 1.2rem 0}}
    a{{color:#6366f1;text-decoration:none}} a:hover{{text-decoration:underline}}
    /* ── New Connection modal ─────────────────────────────────────────── */
    .conn-overlay{{display:none;position:fixed;inset:0;background:rgba(0,0,0,.72);z-index:2000;align-items:center;justify-content:center}}
    .conn-overlay.open{{display:flex}}
    .conn-modal{{background:#111;border:1px solid #222;border-radius:14px;width:480px;max-width:calc(100vw - 2rem);box-shadow:0 24px 64px rgba(0,0,0,.9)}}
    .conn-hd{{padding:1.2rem 1.4rem .5rem;display:flex;align-items:flex-start;justify-content:space-between}}
    .conn-hd-text h2{{font-size:1rem;font-weight:700;color:#f0f0f0;margin:0 0 .2rem}}
    .conn-hd-text p{{font-size:.75rem;color:#777;margin:0}}
    .conn-x{{background:none;border:none;color:#555;cursor:pointer;font-size:1rem;padding:.1rem .4rem;border-radius:4px}}
    .conn-x:hover{{color:#ccc;background:#1a1a1a}}
    .conn-body{{padding:.8rem 1.4rem .4rem}}
    .conn-status{{font-size:.78rem;padding:.45rem .8rem;border-radius:7px;margin-bottom:.85rem}}
    .conn-status.ok{{background:#0a1a0a;color:#4ade80;border:1px solid #1a3a1a}}
    .conn-status.err{{background:#1a0a0a;color:#f87171;border:1px solid #3d1a1a}}
    .conn-row{{display:flex;flex-direction:column;gap:.22rem;margin-bottom:.85rem}}
    .conn-row label{{font-size:.74rem;font-weight:600;color:#bbb}}
    .conn-row input{{background:#0a0a0a;border:1px solid #2a2a2a;border-radius:8px;padding:.5rem .85rem;color:#e0e0e0;font-size:.85rem;outline:none;width:100%;box-sizing:border-box;transition:border-color .15s}}
    .conn-row input:focus{{border-color:#6366f1}}
    .conn-row input::placeholder{{color:#444}}
    .conn-step2{{display:none}}
    .conn-step2.visible{{display:block}}
    .conn-ft{{padding:.6rem 1.4rem 1.2rem;display:flex;gap:.6rem;justify-content:flex-end}}
    .conn-btn{{background:#6366f1;color:#fff;border:none;border-radius:8px;padding:.5rem 1.4rem;cursor:pointer;font-size:.85rem;font-weight:600;transition:background .15s}}
    .conn-btn:hover:not(:disabled){{background:#4f46e5}}
    .conn-btn:disabled{{opacity:.45;cursor:not-allowed}}
    .conn-cancel{{background:none;border:1px solid #2a2a2a;color:#888;border-radius:8px;padding:.5rem 1.1rem;cursor:pointer;font-size:.85rem}}
    .conn-cancel:hover{{background:#1a1a1a;color:#ccc}}
    .tb-connect{{background:#6366f1;color:#fff;border:none;border-radius:7px;padding:.28rem .8rem;font-size:.78rem;font-weight:600;cursor:pointer;margin-left:.5rem;transition:background .15s}}
    .tb-connect:hover{{background:#4f46e5}}
  </style>
</head>
<body>
  <aside id="sidebar">
    <div class="sb-brand">
      <div class="sb-logo">🤖</div>
      <div>
        <div class="sb-brand-name">CF AI</div>
        <div class="sb-brand-sub">{session.get('odoo_db', cfg.odoo_db)}</div>
      </div>
    </div>
    <button class="sb-new" onclick="newSession()"><span>＋</span> New Chat <kbd>⌘N</kbd></button>
    <div class="sb-section">Recent</div>
    <div id="sb-history"></div>
    <div class="sb-bottom">
      <a class="sb-link" href="/tools" target="_blank">🔧 Tools</a>
      <a class="sb-link" href="/health" target="_blank">💚 Health</a>
      <button class="sb-link" onclick="openConfig()">⚙ Settings</button>
      <a class="sb-link" href="/rag/documents" target="_blank">📄 Knowledge Base</a>
      <a class="sb-link" href="/logout">🚪 Logout</a>
      <div class="sb-avatar">
        <div class="sb-av-circle">{initials}</div>
        <div class="sb-av-name">{username}</div>
      </div>
    </div>
  </aside>

  <div id="main">
    <div id="topbar">
      <button class="tb-ham" onclick="toggleSidebar()">☰</button>
      <span id="tb-title">New Chat</span>
      <span class="tb-badge" id="tb-msgcount" style="display:none">0 msgs</span>
      <a class="tb-link" href="/mcp" target="_blank">MCP</a>
      <button class="tb-connect" onclick="openConnect()">＋ New Connection</button>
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
        <textarea id="input" rows="1" placeholder="Connect to Odoo first using ＋ New Connection…" disabled></textarea>
        <button id="send" onclick="sendMessage()" title="Send (Enter)" disabled>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <line x1="22" y1="2" x2="11" y2="13"></line>
            <polygon points="22 2 15 22 11 13 2 9 22 2"></polygon>
          </svg>
        </button>
      </div>
      <div class="input-hint">Enter to send · Shift+Enter for new line</div>
    </div>
  </div>

  <!-- Config Modal -->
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
          <div class="cfg-row"><label>URL</label><input id="cOdooUrl" type="url" placeholder="https://myodoo.example.com"/></div>
          <div class="cfg-row"><label>Database</label><input id="cOdooDb" type="text" placeholder="mydb"/></div>
          <div class="cfg-row"><label>Username</label><input id="cOdooUser" type="text" placeholder="admin" autocomplete="username"/></div>
          <div class="cfg-row"><label>Password</label><input id="cOdooPass" type="password" placeholder="leave *** to keep current" autocomplete="current-password"/></div>
        </div>
      </div>
      <div class="cfg-ft">
        <button class="cfg-cancel" onclick="closeConfig()">Cancel</button>
        <button class="cfg-save" id="cfgSaveBtn" onclick="saveConfig()">Save &amp; Apply</button>
      </div>
    </div>
  </div>

  <!-- New Connection Modal -->
  <div class="conn-overlay" id="connOverlay" onclick="if(event.target===this)closeConnect()">
    <div class="conn-modal">
      <div class="conn-hd">
        <div class="conn-hd-text">
          <h2>New Odoo Connection</h2>
          <p>Configure your ERP integration in two steps.</p>
        </div>
        <button class="conn-x" onclick="closeConnect()">✕</button>
      </div>
      <div class="conn-body">
        <div id="connStatus" class="conn-status" style="display:none"></div>
        <!-- Step 1: URL + DB -->
        <div id="connStep1">
          <div class="conn-row">
            <label>Odoo URL *</label>
            <input id="cUrl" type="url" placeholder="https://your-odoo-instance.com"/>
          </div>
          <div class="conn-row">
            <label>Odoo Database Name *</label>
            <input id="cDb" type="text" placeholder="your_database_name"/>
          </div>
        </div>
        <!-- Step 2: Credentials (shown after successful connection test) -->
        <div class="conn-step2" id="connStep2">
          <div class="conn-row">
            <label>Odoo Username *</label>
            <input id="cUser" type="text" placeholder="admin@example.com" autocomplete="username"/>
          </div>
          <div class="conn-row">
            <label>Odoo Password *</label>
            <input id="cPass" type="password" placeholder="Enter password" autocomplete="current-password"/>
          </div>
        </div>
      </div>
      <div class="conn-ft">
        <button class="conn-cancel" onclick="closeConnect()">Cancel</button>
        <button class="conn-btn" id="connBtn" onclick="connNextStep()">Test Connection</button>
      </div>
    </div>
  </div>

<script>
  let sessionId    = null;
  let sessionList  = [];
  let msgCount     = 0;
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

  // ── Send message ───────────────────────────────────────────────────────────
  async function sendMessage() {{
    const input = document.getElementById('input');
    const msg   = input.value.trim();
    if (!msg) return;

    input.value = '';
    input.style.height = 'auto';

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
      const dataLines  = fc.rows.slice(0, 1000).map(r => '| ' + r.join(' | ') + ' |');
      const table      = [headerLine, sepLine, ...dataLines].join('\\n');
      payload.message  = msg + '\\n\\n[Attached: **' + fc.filename + '** — ' + fc.total + ' rows]\\n\\n' + table
        + (fc.total > 1000 ? '\\n*(... ' + (fc.total-1000) + ' more rows not shown)*' : '')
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
      // Only redirect on genuine auth failures, not server errors
      if (res.redirected) {{
        typing.remove(); window.location.href = '/login'; return;
      }}
      let data;
      try {{ data = await res.json(); }} catch(_) {{
        typing.remove();
        appendMessage('error', '⚠️ Server error (status ' + res.status + '). Please try again.', '', [], []);
        document.getElementById('send').disabled = false;
        document.getElementById('input').focus();
        return;
      }}
      typing.remove();

      if (res.status === 401 || data.error === 'session_expired') {{
        window.location.href = '/login'; return;
      }} else if (data.error === 'not_connected') {{
        disableChat(); openConnect();
      }} else if (data.error && !data.content) {{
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
        addToHistory(sessionId, title);
      }}
    }} catch(e) {{
      typing.remove();
      appendMessage('error', '⚠️ Network error: ' + e.message, '', [], []);
    }}

    document.getElementById('send').disabled = false;
    input.focus();
  }}

  // ──────────────────────────────────────────────────────────────────────────
  // ── Sidebar helpers ────────────────────────────────────────────────────────
  function escHtml(t) {{ return t.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }}

  function addToHistory(id, title) {{
    const idx = sessionList.findIndex(s => s.id === id);
    if (idx >= 0) {{ sessionList[idx].title = title; }} else {{ sessionList.unshift({{id, title}}); }}
    renderHistory();
    setActiveItem(id);
  }}

  function renderHistory() {{
    const el = document.getElementById('sb-history');
    el.innerHTML = '';
    sessionList.forEach(s => {{
      const item = document.createElement('div');
      item.className = 'sb-item' + (s.id === sessionId ? ' active' : '');
      item.dataset.id = s.id;
      const nameSpan = document.createElement('span');
      nameSpan.className = 'sb-item-name';
      nameSpan.textContent = s.title || s.id;
      const delBtn = document.createElement('button');
      delBtn.className = 'sb-del-btn';
      delBtn.title = 'Delete';
      delBtn.textContent = '✕';
      delBtn.onclick = (evt) => deleteSession(evt, s.id);
      item.appendChild(document.createTextNode('💬 '));
      item.appendChild(nameSpan);
      item.appendChild(delBtn);
      item.onclick = () => loadSession(s.id);
      el.appendChild(item);
    }});
  }}

  function setActiveItem(id) {{
    document.querySelectorAll('.sb-item').forEach(el => el.classList.toggle('active', el.dataset.id === String(id)));
  }}

  async function loadSession(id) {{
    if (id === sessionId) return;
    const res  = await fetch('/chat/sessions/' + id);
    if (!res.ok) {{
      if (res.status === 401) {{ window.location.href = '/login'; }}
      return;
    }}
    const data = await res.json();
    sessionId = id;
    msgCount  = 0;
    document.getElementById('tb-title').textContent = data.title || id;
    const msgs = document.getElementById('messages');
    msgs.innerHTML = '';
    (data.messages || []).forEach(m => {{
      const content = (typeof m.content === 'string' && m.content) ? m.content : null;
      if (!content) return;  // skip null/empty/non-string (e.g. tool_calls messages)
      if (m.role === 'user')      {{ msgCount++; appendMessage('user',      content, '', [], []); }}
      else if (m.role === 'assistant') {{ msgCount++; appendMessage('assistant', content, '', [], []); }}
    }});
    updateMsgCount(msgCount);
    setActiveItem(id);
  }}

  async function deleteSession(evt, id) {{
    evt.stopPropagation();
    if (!confirm('Delete this chat?')) return;
    await fetch('/chat/session/' + id, {{method: 'DELETE'}});
    sessionList = sessionList.filter(s => s.id !== id);
    if (sessionId === id) newSession();
    else renderHistory();
  }}

  async function loadSessionList() {{
    try {{
      const res  = await fetch('/chat/sessions');
      if (!res.ok) return;
      const data = await res.json();
      sessionList = data.map(s => ({{id: s.id, title: s.title}}));
      renderHistory();
    }} catch(e) {{}}
  }}

  function toggleSidebar() {{ document.getElementById('sidebar').classList.toggle('collapsed'); }}

  function updateMsgCount(n) {{
    const el = document.getElementById('tb-msgcount');
    el.textContent = n + ' msg' + (n !== 1 ? 's' : '');
    el.style.display = n ? '' : 'none';
  }}

  function useChip(text) {{ document.getElementById('input').value = text; sendMessage(); }}

  // ── simple markdown renderer ──────────────────────────────────────────────
  function renderMarkdown(text) {{
    if (!text) return '';
    return text
      .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
      .replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>')
      .replace(/\*(.+?)\*/g,'<em>$1</em>')
      .replace(/`([^`]+)`/g,'<code>$1</code>')
      .replace(/\\n/g,'<br>');
  }}

  // ── appendMessage ─────────────────────────────────────────────────────────
  function appendMessage(role, text, extra, openLinks, exports, imageUrl) {{
    const row = document.createElement('div');
    row.className = 'msg-row ' + (role === 'user' ? 'user' : role === 'error' ? 'error' : 'assistant');
    const av = document.createElement('div');
    av.className = 'msg-av ' + (role === 'user' ? 'user-av' : 'ai-av');
    av.textContent = role === 'user' ? '{initials}' : '🤖';
    const body = document.createElement('div');
    body.className = 'msg-body';
    const bubble = document.createElement('div');
    bubble.className = 'msg-bubble';
    if (role === 'assistant' || role === 'error') {{
      bubble.innerHTML = renderMarkdown(text || '');
    }} else {{
      (text || '').split('\\n').forEach((line, i) => {{
        if (i > 0) bubble.appendChild(document.createElement('br'));
        bubble.appendChild(document.createTextNode(line));
      }});
    }}
    if (imageUrl) {{
      const img = document.createElement('img'); img.className = 'user-img'; img.src = imageUrl;
      bubble.appendChild(img);
    }}
    (openLinks || []).forEach(link => {{
      const btn = document.createElement('a');
      btn.className = 'open-btn'; btn.href = link.url; btn.target = '_blank'; btn.rel = 'noopener noreferrer';
      btn.textContent = '🔗 ' + (link.label || 'Open in Odoo');
      bubble.appendChild(document.createElement('br')); bubble.appendChild(btn);
    }});
    (exports || []).forEach(exp => {{
      const btn = document.createElement('a');
      btn.className = 'dl-btn';
      btn.textContent = '⬇️ Download ' + exp.filename + ' (' + exp.record_count + ' rows)';
      btn.href = 'data:application/' + (exp.format === 'xlsx' ? 'vnd.openxmlformats-officedocument.spreadsheetml.sheet' : 'octet-stream') + ';base64,' + exp.content_b64;
      btn.download = exp.filename;
      bubble.appendChild(document.createElement('br')); bubble.appendChild(btn);
    }});
    body.appendChild(bubble);
    if (extra) {{ const info = document.createElement('div'); info.className = 'tool-info'; info.textContent = extra; body.appendChild(info); }}
    row.appendChild(av); row.appendChild(body);
    document.getElementById('messages').appendChild(row);
    row.scrollIntoView({{behavior:'smooth'}});
    return row;
  }}

  function appendTyping() {{
    const row = document.createElement('div'); row.className = 'msg-row assistant';
    const av = document.createElement('div'); av.className = 'msg-av ai-av'; av.textContent = '🤖';
    const body = document.createElement('div'); body.className = 'msg-body';
    const bubble = document.createElement('div'); bubble.className = 'typing-bubble';
    bubble.innerHTML = '<span class="dot"></span><span class="dot"></span><span class="dot"></span>';
    body.appendChild(bubble); row.appendChild(av); row.appendChild(body);
    document.getElementById('messages').appendChild(row);
    row.scrollIntoView({{behavior:'smooth'}});
    return row;
  }}

  // ── Boot ──────────────────────────────────────────────────────────────────
  loadSessionList();
  checkConnection();

  function newSession() {{
    sessionId = null; msgCount = 0;
    clearFile();
    document.getElementById('tb-title').textContent = 'New Chat';
    updateMsgCount(0);
    setActiveItem(null);
    const msgs = document.getElementById('messages');
    msgs.innerHTML = `
      <div id="welcome">
        <div class="wlc-icon">🤖</div>
        <h2>What can I help with?</h2>
        <p>Ask anything about your Odoo data — search records, run reports, or operate Odoo using natural language.</p>
        <div class="wlc-chips">
          <button class="wlc-chip" onclick="useChip('How many sale orders are in draft state?')">📊 Sale orders in draft</button>
          <button class="wlc-chip" onclick="useChip('Show me the top 10 customers by name')">👥 Top 10 customers</button>
          <button class="wlc-chip" onclick="useChip('Total sales grouped by customer')">💰 Sales by customer</button>
          <button class="wlc-chip" onclick="useChip('Show all products with stock below 5')">📦 Low stock products</button>
        </div>
      </div>`;
  }}

  // ── Config modal ──────────────────────────────────────────────────────────
  function openConfig() {{
    document.getElementById('cfgOverlay').classList.add('open');
    document.getElementById('cfgMsg').innerHTML = '';
    fetch('/admin/config').then(r=>r.json()).then(d=>{{
      document.getElementById('cOdooUrl').value  = d.ODOO_URL  || '';
      document.getElementById('cOdooDb').value   = d.ODOO_DB   || '';
      document.getElementById('cOdooUser').value = d.ODOO_USER || '';
      document.getElementById('cOdooPass').value = d.ODOO_PASSWORD || '';
    }}).catch(e=>showCfgMsg('err','Failed to load: '+e.message));
  }}
  function closeConfig() {{ document.getElementById('cfgOverlay').classList.remove('open'); }}
  async function saveConfig() {{
    const btn = document.getElementById('cfgSaveBtn');
    btn.disabled = true; btn.textContent = 'Saving…';
    const payload = {{
      ODOO_URL: document.getElementById('cOdooUrl').value.trim(),
      ODOO_DB:  document.getElementById('cOdooDb').value.trim(),
      ODOO_USER: document.getElementById('cOdooUser').value.trim(),
      ODOO_PASSWORD: document.getElementById('cOdooPass').value,
    }};
    try {{
      const res = await fetch('/admin/config/save', {{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(payload)}});
      const data = await res.json();
      if (data.error) showCfgMsg('err','⚠ '+data.error);
      else showCfgMsg('ok','✓ Saved and applied — no restart needed.');
    }} catch(e) {{ showCfgMsg('err','⚠ Network error: '+e.message); }}
    finally {{ btn.disabled=false; btn.textContent='Save & Apply'; }}
  }}
  function showCfgMsg(type,text) {{
    const el=document.getElementById('cfgMsg');
    el.innerHTML='<div class="cfg-'+type+'">'+text+'</div>';
    if(type==='ok') setTimeout(()=>{{el.innerHTML='';}},4000);
  }}
  document.addEventListener('keydown', e=>{{ if(e.key==='Escape') {{ closeConfig(); closeConnect(); }} }});

  // ── New Connection modal ──────────────────────────────────────────────────
  let connStep = 1;

  function openConnect() {{
    connStep = 1;
    document.getElementById('connOverlay').classList.add('open');
    document.getElementById('connStep1').style.display = '';
    document.getElementById('connStep2').classList.remove('visible');
    document.getElementById('connBtn').textContent = 'Test Connection';
    document.getElementById('connBtn').disabled = false;
    document.getElementById('connStatus').style.display = 'none';
    document.getElementById('cUrl').value = '';
    document.getElementById('cDb').value = '';
    document.getElementById('cUser').value = '';
    document.getElementById('cPass').value = '';
    document.getElementById('cUrl').focus();
  }}

  function closeConnect() {{ document.getElementById('connOverlay').classList.remove('open'); }}

  function showConnStatus(type, msg) {{
    const el = document.getElementById('connStatus');
    el.className = 'conn-status ' + type;
    el.textContent = msg;
    el.style.display = '';
  }}

  async function connNextStep() {{
    const btn = document.getElementById('connBtn');
    if (connStep === 1) {{
      const url = document.getElementById('cUrl').value.trim();
      const db  = document.getElementById('cDb').value.trim();
      if (!url || !db) {{ showConnStatus('err', 'Please fill in both fields.'); return; }}
      btn.disabled = true; btn.textContent = 'Testing…';
      try {{
        const res  = await fetch('/connect/test', {{
          method: 'POST',
          headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{url, db}})
        }});
        const data = await res.json();
        if (data.error) {{
          showConnStatus('err', '⚠ ' + data.error);
          btn.disabled = false; btn.textContent = 'Test Connection';
        }} else {{
          showConnStatus('ok', '✓ Connected to Odoo ' + (data.version || '') + '. Enter your credentials below.');
          connStep = 2;
          document.getElementById('connStep2').classList.add('visible');
          btn.disabled = false; btn.textContent = 'Save & Connect';
          document.getElementById('cUser').focus();
        }}
      }} catch(e) {{
        showConnStatus('err', '⚠ Network error: ' + e.message);
        btn.disabled = false; btn.textContent = 'Test Connection';
      }}
    }} else {{
      const url  = document.getElementById('cUrl').value.trim();
      const db   = document.getElementById('cDb').value.trim();
      const user = document.getElementById('cUser').value.trim();
      const pass = document.getElementById('cPass').value;
      if (!user || !pass) {{ showConnStatus('err', 'Please enter username and password.'); return; }}
      btn.disabled = true; btn.textContent = 'Connecting…';
      try {{
        const res  = await fetch('/connect/save', {{
          method: 'POST',
          headers: {{'Content-Type': 'application/json'}},
          body: JSON.stringify({{url, db, username: user, password: pass}})
        }});
        const data = await res.json();
        if (data.error) {{
          showConnStatus('err', '⚠ ' + data.error);
          btn.disabled = false; btn.textContent = 'Save & Connect';
        }} else {{
          showConnStatus('ok', '✓ Connected! You can now start chatting.');
          setTimeout(() => {{ closeConnect(); enableChat(); }}, 1000);
        }}
      }} catch(e) {{
        showConnStatus('err', '⚠ ' + e.message);
        btn.disabled = false; btn.textContent = 'Save & Connect';
      }}
    }}
  }}

  async function checkConnection() {{
    try {{
      const res  = await fetch('/connect/status');
      const data = await res.json();
      if (data.connected) {{ enableChat(); }} else {{ disableChat(); }}
    }} catch(e) {{ disableChat(); }}
  }}

  function enableChat() {{
    const inp  = document.getElementById('input');
    const send = document.getElementById('send');
    inp.disabled  = false;
    send.disabled = false;
    inp.placeholder = 'Ask anything about your Odoo data…';
    const banner = document.getElementById('not-connected-banner');
    if (banner) banner.remove();
  }}

  function disableChat() {{
    const inp  = document.getElementById('input');
    const send = document.getElementById('send');
    inp.disabled  = true;
    send.disabled = true;
    inp.placeholder = 'Connect to Odoo first using ＋ New Connection…';
    // Show banner if not already there
    if (!document.getElementById('not-connected-banner')) {{
      const msgs = document.getElementById('messages');
      const banner = document.createElement('div');
      banner.id = 'not-connected-banner';
      banner.style.cssText = 'position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1rem;background:rgba(255,255,255,.92);z-index:10';
      banner.innerHTML = '<div style="font-size:2rem">🔌</div>'
        + '<div style="font-size:1rem;font-weight:700;color:#111">Not connected to Odoo</div>'
        + '<div style="font-size:.85rem;color:#6b7280">Click <strong>＋ New Connection</strong> in the top bar to get started.</div>'
        + '<button onclick="openConnect()" style="background:#6366f1;color:#fff;border:none;border-radius:8px;padding:.5rem 1.4rem;cursor:pointer;font-size:.85rem;font-weight:600">＋ New Connection</button>';
      msgs.style.position = 'relative';
      msgs.appendChild(banner);
    }}
  }}

  document.getElementById('input').addEventListener('keydown', e => {{
    if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); sendMessage(); }}
  }});
  document.getElementById('input').addEventListener('input', function() {{
    this.style.height = 'auto';
    this.style.height = Math.min(this.scrollHeight, 140) + 'px';
  }});
</script>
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
    if not message:
        return jsonify({"error": "message is required"}), 400

    history = body.get("history") or []
    history.append({"role": "user", "content": message})

    try:
        agent, task_type, agent_label = route_agent(message, get_odoo())
        result = agent.chat(history)
        result['task_type']   = task_type
        result['agent_used']  = agent_label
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

    # Require an active session connection
    conn_url  = session.get("conn_url")
    conn_db   = session.get("conn_db")
    conn_user = session.get("conn_user")
    conn_pass = session.get("conn_password")
    if not conn_url:
        return jsonify({"error": "not_connected"}), 403

    username = session.get("username", "__anon__")
    user_store = _chat_store.setdefault(username, {})
    sess_data  = user_store.setdefault(session_id, {"title": "", "messages": [], "updated_at": ""})
    # Guard: old/corrupt sessions may lack "messages" key
    if "messages" not in sess_data or not isinstance(sess_data["messages"], list):
        sess_data["messages"] = []
    history = sess_data["messages"]
    # keep legacy in-memory dict in sync
    _sessions[session_id] = history

    if image_b64:
        # deepseek-chat is text-only; note the image but only pass the text
        try:
            import base64 as _b64
            raw = _b64.b64decode(image_b64)
            size_kb = round(len(raw) / 1024, 1)
        except Exception:
            size_kb = 0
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
        sess_client = OdooClient(url=conn_url, db=conn_db, username=conn_user, password=conn_pass)
        agent, task_type, agent_label = route_agent(message, sess_client)
        result = agent.chat(history)
        result['task_type']  = task_type
        result['agent_used'] = agent_label
    except Exception as e:
        _log.exception("Chat session error")
        # Remove the user message we just appended so history stays clean
        # (no dangling user turn without an assistant reply)
        if history and history[-1].get("role") == "user":
            history.pop()
        _save_history(_chat_store)
        return jsonify({"error": str(e)}), 500

    history.append({"role": "assistant", "content": result["content"]})

    # Persist: update title (first user message, max 60 chars) and timestamp
    if not sess_data["title"]:
        sess_data["title"] = message[:60] + ("…" if len(message) > 60 else "")
    sess_data["updated_at"] = datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    _save_history(_chat_store)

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
        if tc.get("tool") in ("export_to_csv", "create_excel_file")
        and isinstance(tc.get("result"), dict) and tc["result"].get("content_b64")
    ]

    result["session_id"]     = session_id
    result["history_length"] = len(history)
    result["open_records"]   = open_records
    result["exports"]        = exports

    # Use json.dumps with default=str to safely handle datetime/Decimal objects
    # from Odoo XML-RPC that are not natively JSON-serializable.
    try:
        import json as _json
        resp_body = _json.dumps(result, default=str, ensure_ascii=False)
        return Response(resp_body, content_type="application/json; charset=utf-8")
    except Exception as e:
        _log.exception("Response serialization error")
        return jsonify({"error": f"Response build error: {e}"}), 500


@app.delete("/chat/session/<session_id>")
@login_required
def clear_session(session_id: str):
    _sessions.pop(session_id, None)
    username = session.get("username", "__anon__")
    _chat_store.get(username, {}).pop(session_id, None)
    _save_history(_chat_store)
    return jsonify({"session_id": session_id, "cleared": True})


@app.get("/chat/sessions")
@login_required
def list_sessions():
    """Return list of sessions for the logged-in user, newest first."""
    username   = session.get("username", "__anon__")
    user_store = _chat_store.get(username, {})
    items = [
        {"id": sid, "title": data.get("title") or sid, "updated_at": data.get("updated_at", "")}
        for sid, data in user_store.items()
    ]
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return jsonify(items)


@app.get("/chat/sessions/<session_id>")
@login_required
def get_session(session_id: str):
    """Return full message history for one session."""
    username  = session.get("username", "__anon__")
    sess_data = _chat_store.get(username, {}).get(session_id)
    if not sess_data:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "id":         session_id,
        "title":      sess_data.get("title", ""),
        "updated_at": sess_data.get("updated_at", ""),
        "messages":   sess_data.get("messages", []),
    })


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
            "rows":     rows[:1000],
            "total":    len(rows),
            "filename": body.get("file_name", "file"),
        })
    except Exception as e:
        _log.exception("File parse error")
        return jsonify({"error": f"Failed to parse file: {e}"}), 500


# ─────────────────────────────── /rag ────────────────────────────────────────

@app.get("/rag/documents")
@login_required
def rag_documents_page():
    """Document management UI for the RAG knowledge base."""
    try:
        from .rag import list_documents
        docs   = list_documents()
        rag_ok = True
    except ImportError:
        docs   = []
        rag_ok = False

    rows_html = ""
    for d in docs:
        rows_html += (
            f"<tr>"
            f"<td>{d['filename']}</td>"
            f"<td style='text-align:center'>{d['chunks']}</td>"
            f"<td>"
            f"<form method='POST' action='/rag/document/{d['doc_id']}/delete' style='display:inline'>"
            f"<button class='danger' onclick=\"return confirm('Remove this document?')\">Remove</button>"
            f"</form>"
            f"</td></tr>"
        )
    if not rows_html:
        rows_html = "<tr><td colspan='3' style='color:#8b949e;text-align:center'>No documents indexed yet</td></tr>"

    not_installed = ""
    if not rag_ok:
        not_installed = (
            '<div style="background:#1a0808;border:1px solid #3d1a1a;color:#f87171;'
            'padding:.75rem 1rem;border-radius:6px;margin-bottom:1rem">'
            'chromadb not installed. Run: <code>pip install chromadb pypdf</code> '
            'then restart the server.</div>'
        )

    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Knowledge Base — CF AI</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;padding:2rem}}
    h1{{margin-bottom:1.5rem;font-size:1.3rem}}
    nav{{margin-bottom:1.5rem}}
    nav a{{color:#58a6ff;text-decoration:none;margin-right:1rem;font-size:.85rem}}
    table{{width:100%;border-collapse:collapse;margin-bottom:2rem}}
    th,td{{border:1px solid #30363d;padding:.5rem .8rem;text-align:left;font-size:.85rem}}
    th{{background:#161b22;color:#8b949e}}
    button{{background:#238636;color:#fff;border:none;border-radius:4px;padding:.35rem .8rem;cursor:pointer;font-size:.85rem}}
    button.danger{{background:#b91c1c}}
    button:hover{{opacity:.85}}
    .card{{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:1.5rem;max-width:520px}}
    h2{{font-size:1rem;margin-bottom:.5rem;color:#8b949e}}
    .sub{{font-size:.78rem;color:#6b7280;margin-bottom:1rem;line-height:1.5}}
    .row{{display:flex;gap:.5rem;margin-bottom:.8rem;align-items:center}}
    .row label{{width:70px;font-size:.82rem;color:#8b949e;flex-shrink:0}}
    input[type=file]{{background:#0d1117;border:1px solid #30363d;border-radius:4px;
      padding:.35rem .6rem;color:#e6edf3;font-size:.82rem;flex:1}}
    .msg{{margin-top:.7rem;padding:.4rem .8rem;border-radius:6px;font-size:.82rem}}
    .msg.ok{{background:#0a1a0a;border:1px solid #1a3a1a;color:#4ade80}}
    .msg.err{{background:#1a0a0a;border:1px solid #3d1a1a;color:#f87171}}
    code{{background:#0d1117;padding:2px 6px;border-radius:3px;font-size:.8rem;border:1px solid #30363d}}
  </style>
</head>
<body>
  <nav><a href="/chat">← Back to Chat</a><a href="/logout">Logout</a></nav>
  <h1>📄 Knowledge Base</h1>
  {not_installed}

  <table>
    <tr><th>Document</th><th>Chunks</th><th>Actions</th></tr>
    {rows_html}
  </table>

  <div class="card">
    <h2>Upload Document</h2>
    <p class="sub">Supports PDF, TXT, and CSV files. Documents are chunked and indexed for
    semantic search — DeepSeek will automatically search them when relevant.</p>
    <div id="msg"></div>
    <div class="row">
      <label>File</label>
      <input type="file" id="fileInput" accept=".pdf,.txt,.csv">
    </div>
    <button onclick="uploadFile()">Upload &amp; Index</button>
  </div>

<script>
async function uploadFile() {{
  const input = document.getElementById('fileInput');
  const msg   = document.getElementById('msg');
  if (!input.files[0]) {{ msg.innerHTML = '<div class="msg err">Please select a file.</div>'; return; }}
  const file = input.files[0];
  msg.innerHTML = '<div class="msg">⏳ Uploading and indexing — this may take a moment...</div>';
  const reader = new FileReader();
  reader.onload = async function(e) {{
    const b64 = e.target.result.split(',')[1];
    try {{
      const res  = await fetch('/rag/upload', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{file_b64: b64, filename: file.name, mime: file.type}})
      }});
      const data = await res.json();
      if (data.error) {{
        msg.innerHTML = '<div class="msg err">⚠ ' + data.error + '</div>';
      }} else {{
        msg.innerHTML = '<div class="msg ok">✓ Indexed ' + data.chunks + ' chunks from <strong>' + data.filename + '</strong></div>';
        setTimeout(() => location.reload(), 1800);
      }}
    }} catch(e) {{
      msg.innerHTML = '<div class="msg err">⚠ Network error: ' + e.message + '</div>';
    }}
  }};
  reader.readAsDataURL(file);
}}
</script>
</body>
</html>"""
    return Response(html, content_type="text/html")


@app.post("/rag/upload")
@login_required
def rag_upload():
    """Upload and index a document into the RAG knowledge base."""
    import base64
    body     = request.get_json(silent=True) or {}
    file_b64 = body.get("file_b64", "")
    filename = (body.get("filename") or "document.txt").strip()
    mime     = (body.get("mime") or "").lower()

    if not file_b64:
        return jsonify({"error": "file_b64 is required"}), 400
    try:
        raw = base64.b64decode(file_b64)
    except Exception as e:
        return jsonify({"error": f"Invalid base64: {e}"}), 400

    try:
        if filename.lower().endswith(".pdf") or "pdf" in mime:
            from .rag import pdf_to_text
            text = pdf_to_text(raw)
        elif filename.lower().endswith(".csv"):
            text = raw.decode("utf-8-sig", errors="replace")
        else:
            text = raw.decode("utf-8", errors="replace")
    except ImportError as e:
        return jsonify({"error": str(e)}), 500
    except Exception as e:
        return jsonify({"error": f"Failed to extract text: {e}"}), 400

    if not text.strip():
        return jsonify({"error": "No text could be extracted from the file"}), 400

    try:
        from .rag import add_document
        result = add_document(filename, text)
    except ImportError:
        return jsonify({"error": "chromadb not installed. Run: pip install chromadb pypdf"}), 500
    except Exception as e:
        _log.exception("RAG upload error")
        return jsonify({"error": str(e)}), 500

    return jsonify(result)


@app.post("/rag/document/<doc_id>/delete")
@login_required
def rag_document_delete_form(doc_id: str):
    """Delete a document (form POST from the UI)."""
    try:
        from .rag import delete_document
        delete_document(doc_id)
    except Exception as e:
        _log.warning("RAG delete error: %s", e)
    return redirect("/rag/documents")


@app.delete("/rag/document/<doc_id>")
@login_required
def rag_document_delete_api(doc_id: str):
    """Delete a document (JSON API)."""
    try:
        from .rag import delete_document
        result = delete_document(doc_id)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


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
