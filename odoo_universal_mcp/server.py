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


# ─────────────────────────────── /chat ───────────────────────────────────────

@app.get("/chat")
@login_required
def chat_ui():
    """Browser chat UI — send messages to DeepSeek + Odoo via a simple web page."""
    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Odoo AI Chat</title>
  <style>
    *{{box-sizing:border-box;margin:0;padding:0}}
    body{{font-family:system-ui,sans-serif;background:#0d1117;color:#e6edf3;height:100vh;display:flex;flex-direction:column}}
    header{{background:#161b22;border-bottom:1px solid #30363d;padding:1rem 1.5rem;display:flex;align-items:center;gap:.75rem}}
    header h1{{font-size:1.1rem;font-weight:600}}
    .badge{{background:#238636;color:#fff;font-size:.7rem;padding:2px 8px;border-radius:10px}}
    #messages{{flex:1;overflow-y:auto;padding:1.5rem;display:flex;flex-direction:column;gap:1rem}}
    .msg{{max-width:75%;padding:.75rem 1rem;border-radius:12px;line-height:1.5;white-space:pre-wrap;word-break:break-word}}
    .user{{background:#1f6feb;align-self:flex-end;border-radius:12px 12px 2px 12px}}
    .assistant{{background:#21262d;align-self:flex-start;border-radius:12px 12px 12px 2px;border:1px solid #30363d}}
    .tool-info{{font-size:.75rem;color:#8b949e;margin-top:.4rem}}
    .open-btn{{display:inline-block;margin-top:.5rem;margin-right:.4rem;background:#1f6feb;color:#fff;border:none;border-radius:6px;padding:.35rem .9rem;font-size:.82rem;cursor:pointer;text-decoration:none}}
    .open-btn:hover{{background:#388bfd;color:#fff}}
    .dl-btn{{display:inline-block;margin-top:.5rem;margin-right:.4rem;background:#238636;color:#fff;border:none;border-radius:6px;padding:.35rem .9rem;font-size:.82rem;cursor:pointer;text-decoration:none}}
    .dl-btn:hover{{background:#2ea043;color:#fff}}
    .attach-bar{{background:#161b22;padding:.35rem 1.5rem;border-top:1px solid #30363d;display:flex;align-items:center;gap:.5rem;font-size:.8rem;color:#8b949e}}
    .attach-bar input[type=file]{{display:none}}
    .attach-label{{cursor:pointer;background:#21262d;border:1px solid #30363d;border-radius:6px;padding:.25rem .7rem;color:#c9d1d9;font-size:.8rem}}
    .attach-label:hover{{background:#30363d}}
    .file-badge{{background:#1f3a5f;color:#79c0ff;border-radius:4px;padding:2px 8px;font-size:.75rem}}.img-preview{{height:40px;border-radius:4px;vertical-align:middle;margin-right:4px}}.user-img{{max-width:220px;max-height:160px;border-radius:8px;display:block;margin-top:.4rem}}
    .import-info{{background:#1a2f1a;border:1px solid #238636;border-radius:6px;padding:.5rem .8rem;font-size:.8rem;color:#7ee787;margin-top:.4rem}}
    .error{{background:#3d1a1a;border:1px solid #f85149;color:#f85149}}
    .typing{{background:#21262d;align-self:flex-start;border-radius:12px;padding:.75rem 1rem;border:1px solid #30363d}}
    .dot{{display:inline-block;width:7px;height:7px;background:#8b949e;border-radius:50%;animation:blink 1.2s infinite}}
    .dot:nth-child(2){{animation-delay:.3s}}.dot:nth-child(3){{animation-delay:.6s}}
    @keyframes blink{{0%,80%,100%{{opacity:.2}}40%{{opacity:1}}}}
    #input-area{{background:#161b22;border-top:1px solid #30363d;padding:1rem 1.5rem;display:flex;gap:.75rem}}
    #input{{flex:1;background:#0d1117;border:1px solid #30363d;border-radius:8px;padding:.6rem 1rem;color:#e6edf3;font-size:.95rem;resize:none;outline:none;max-height:120px}}
    #input:focus{{border-color:#58a6ff}}
    #send{{background:#238636;color:#fff;border:none;border-radius:8px;padding:.6rem 1.2rem;cursor:pointer;font-size:.95rem;white-space:nowrap}}
    #send:hover{{background:#2ea043}}
    #send:disabled{{background:#21262d;color:#8b949e;cursor:not-allowed}}
    #session-bar{{background:#161b22;padding:.4rem 1.5rem;font-size:.75rem;color:#8b949e;border-bottom:1px solid #30363d;display:flex;gap:1.5rem}}
    a{{color:#58a6ff;text-decoration:none}} a:hover{{text-decoration:underline}}
  </style>
</head>
<body>
  <header>
    <span style="font-size:1.5rem">🤖</span>
    <h1>Odoo AI Chat</h1>
    <span class="badge">DeepSeek + Odoo {cfg.odoo_db}</span>
  </header>
  <div id="session-bar">
    <span id="session-label">Session: new</span>
    <a href="#" onclick="newSession()">New session</a>
    <a href="/health" target="_blank">Health</a>
    <a href="/tools" target="_blank">Tools</a>
    <a href="/mcp" target="_blank">MCP Info</a>
  </div>
  <div id="messages">
    <div class="msg assistant">👋 Hello! I'm your Odoo AI assistant connected to <strong>{cfg.odoo_db}</strong>.<br>Ask me anything — I can search, create, update records and answer questions about your data.</div>
  </div>
  <div class="attach-bar">
    <label class="attach-label" for="fileInput">📎 Attach File / Image</label>
    <input type="file" id="fileInput" accept=".csv,.xlsx,.xls,image/*" onchange="attachFile(this)">
    <span id="fileBadge"></span>
  </div>
  <div id="input-area">
    <textarea id="input" rows="1" placeholder="Ask anything, or attach a CSV/Excel file to import…"></textarea>
    <button id="send" onclick="sendMessage()">Send</button>
  </div>

<script>
  let sessionId   = null;
  let attachedFile  = null;  // {{name, headers, rows, total}}
  let attachedImage = null;  // {{name, mime, b64, dataUrl}}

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

    let userDisplay  = msg;
    let userImageUrl = null;
    let payload      = {{message: msg, session_id: sessionId}};

    if (attachedImage) {{
      const img    = attachedImage;
      userDisplay  = msg;
      userImageUrl = img.dataUrl;
      payload.image_b64  = img.b64;
      payload.image_mime = img.mime;
      clearFile();
    }} else if (attachedFile) {{
      const fc = attachedFile;
      userDisplay = msg + '\\n📄 ' + fc.filename + ' (' + fc.total + ' rows)';
      // Build markdown table context (max 200 rows)
      const headerLine = '| ' + fc.headers.join(' | ') + ' |';
      const sepLine    = '|' + fc.headers.map(() => '---').join('|') + '|';
      const dataLines  = fc.rows.slice(0, 200).map(r => '| ' + r.join(' | ') + ' |');
      const table      = [headerLine, sepLine, ...dataLines].join('\\n');
      payload.message  = msg + '\\n\\n[Attached: **' + fc.filename + '** — ' + fc.total + ' rows]\\n\\n' + table
        + (fc.total > 200 ? '\\n*(... ' + (fc.total-200) + ' more rows)*' : '')
        + '\\n\\nPlease process this file according to my request above.';
      clearFile();
    }}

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
        document.getElementById('session-label').textContent = 'Session: ' + sessionId;
        const content   = data.content  || '';
        const openLinks = data.open_records || [];
        const exports   = data.exports  || [];
        const toolsUsed = (data.tool_calls_made || []).map(t => t.tool).join(', ');
        const extra     = toolsUsed ? '🔧 ' + toolsUsed : '';
        appendMessage('assistant', content, extra, openLinks, exports);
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
    const div = document.createElement('div');
    div.className = 'msg ' + (role === 'user' ? 'user' : role === 'error' ? 'error' : 'assistant');

    text.split('\\n').forEach((line, i) => {{
      if (i > 0) div.appendChild(document.createElement('br'));
      div.appendChild(document.createTextNode(line));
    }});

    if (imageUrl) {{
      const img = document.createElement('img');
      img.className = 'user-img';
      img.src = imageUrl;
      div.appendChild(img);
    }}

    // 🔗 Open in Odoo buttons
    (openLinks || []).forEach(link => {{
      div.appendChild(document.createElement('br'));
      const btn = document.createElement('a');
      btn.className = 'open-btn';
      btn.href      = link.url;
      btn.target    = '_blank';
      btn.rel       = 'noopener noreferrer';
      btn.textContent = '🔗 ' + (link.label || 'Open in Odoo');
      div.appendChild(btn);
    }});

    // ⬇️ Download export buttons
    (exports || []).forEach(exp => {{
      div.appendChild(document.createElement('br'));
      const btn = document.createElement('a');
      btn.className = 'dl-btn';
      btn.textContent = '⬇️ Download ' + exp.filename + ' (' + exp.record_count + ' rows)';
      btn.href = 'data:application/' + (exp.format === 'xlsx'
        ? 'vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        : 'octet-stream') + ';base64,' + exp.content_b64;
      btn.download = exp.filename;
      div.appendChild(btn);
    }});

    if (extra) {{
      const info = document.createElement('div');
      info.className = 'tool-info';
      info.textContent = extra;
      div.appendChild(info);
    }}

    document.getElementById('messages').appendChild(div);
    div.scrollIntoView({{behavior: 'smooth'}});
    return div;
  }}

  function appendTyping() {{
    const div = document.createElement('div');
    div.className = 'typing';
    div.innerHTML = '<span class="dot"></span><span class="dot"></span><span class="dot"></span>';
    document.getElementById('messages').appendChild(div);
    div.scrollIntoView({{behavior: 'smooth'}});
    return div;
  }}

  function newSession() {{
    sessionId = null;
    clearFile();
    document.getElementById('session-label').textContent = 'Session: new';
    document.getElementById('messages').innerHTML =
      '<div class="msg assistant">👋 New session started. How can I help?</div>';
  }}

  document.getElementById('input').addEventListener('keydown', e => {{
    if (e.key === 'Enter' && !e.shiftKey) {{ e.preventDefault(); sendMessage(); }}
  }});
  document.getElementById('input').addEventListener('input', function() {{
    this.style.height = 'auto';
    this.style.height = Math.min(this.scrollHeight, 120) + 'px';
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
