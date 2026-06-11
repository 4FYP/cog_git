"""
User authentication — file-based user store with hashed passwords.
Users are stored in users.json next to this file.
"""
import json
import os
import logging
from functools import wraps
from datetime import datetime

from flask import session, redirect, request, url_for
from werkzeug.security import generate_password_hash, check_password_hash

_log = logging.getLogger("odoo_mcp.auth")
_USERS_FILE = os.path.join(os.path.dirname(__file__), "users.json")

ROLES = ("admin", "user", "readonly")


# ── User store ────────────────────────────────────────────────────────────────

def _load() -> dict:
    if not os.path.exists(_USERS_FILE):
        return {}
    try:
        return json.loads(open(_USERS_FILE).read())
    except Exception:
        return {}


def _save(users: dict):
    with open(_USERS_FILE, "w") as f:
        json.dump(users, f, indent=2)


def get_all_users() -> list:
    users = _load()
    return [
        {"username": u, "role": d.get("role", "user"),
         "created_at": d.get("created_at", ""), "active": d.get("active", True)}
        for u, d in users.items()
    ]


def user_exists(username: str) -> bool:
    return username in _load()


def add_user(username: str, password: str, role: str = "user") -> dict:
    username = username.strip().lower()
    if not username or not password:
        return {"error": "Username and password are required."}
    if role not in ROLES:
        return {"error": f"Invalid role. Must be one of: {', '.join(ROLES)}"}
    users = _load()
    if username in users:
        return {"error": f"User '{username}' already exists."}
    users[username] = {
        "password_hash": generate_password_hash(password),
        "role":          role,
        "created_at":    datetime.utcnow().isoformat(),
        "active":        True,
    }
    _save(users)
    return {"success": True, "username": username, "role": role}


def remove_user(username: str) -> dict:
    username = username.strip().lower()
    users = _load()
    if username not in users:
        return {"error": f"User '{username}' not found."}
    del users[username]
    _save(users)
    return {"success": True, "removed": username}


def change_password(username: str, new_password: str) -> dict:
    username = username.strip().lower()
    users = _load()
    if username not in users:
        return {"error": f"User '{username}' not found."}
    users[username]["password_hash"] = generate_password_hash(new_password)
    _save(users)
    return {"success": True, "username": username, "note": "Password updated."}


def set_active(username: str, active: bool) -> dict:
    username = username.strip().lower()
    users = _load()
    if username not in users:
        return {"error": f"User '{username}' not found."}
    users[username]["active"] = active
    _save(users)
    return {"success": True, "username": username, "active": active}


def verify_user(username: str, password: str):
    """Returns user dict if credentials are valid, else None."""
    username = username.strip().lower()
    users = _load()
    u = users.get(username)
    if not u or not u.get("active", True):
        return None
    if check_password_hash(u["password_hash"], password):
        return {"username": username, "role": u.get("role", "user")}
    return None


def add_oauth_user(email: str, name: str, provider: str = "google") -> dict:
    """Create or return an OAuth user (no password — authenticated via provider)."""
    username = email.strip().lower()
    users = _load()
    if username not in users:
        users[username] = {
            "password_hash": None,
            "role":          "user",
            "created_at":    datetime.utcnow().isoformat(),
            "active":        True,
            "oauth_provider": provider,
            "display_name":  name,
            "email":         email,
        }
        _save(users)
        _log.info("OAuth user created: %s via %s", username, provider)
    return {"username": username, "role": users[username].get("role", "user")}


def ensure_default_admin():
    """Create default admin account if no users exist."""
    users = _load()
    if not users:
        result = add_user("admin", "admin123", "admin")
        if result.get("success"):
            _log.warning(
                "No users found — created default admin account. "
                "Username: admin  Password: admin123  "
                "CHANGE THIS IMMEDIATELY via the admin panel or chat."
            )


# ── Flask decorators ──────────────────────────────────────────────────────────

def login_required(f):
    """Redirect to /login if not authenticated (for browser routes)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        from .config import cfg
        if not cfg.auth_enabled:
            return f(*args, **kwargs)
        if session.get("username"):
            return f(*args, **kwargs)
        # API / AJAX calls expect JSON, not an HTML redirect
        if request.method != "GET" or request.is_json:
            from flask import jsonify
            return jsonify({"error": "session_expired", "message": "Session expired. Please log in again."}), 401
        return redirect(f"/login?next={request.path}")
    return decorated


def api_auth_required(f):
    """Check Bearer token or session for API routes (/mcp, /v1/)."""
    @wraps(f)
    def decorated(*args, **kwargs):
        from .config import cfg
        if not cfg.auth_enabled:
            return f(*args, **kwargs)
        # Bearer token check
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer ") and cfg.api_token:
            token = auth_header[7:]
            if token == cfg.api_token:
                return f(*args, **kwargs)
        # Session check (browser-based MCP access)
        if session.get("username"):
            return f(*args, **kwargs)
        from flask import jsonify
        return jsonify({"error": "Unauthorized. Provide Bearer token or log in."}), 401
    return decorated


def require_role(role: str):
    """Decorator: ensure logged-in user has at least the given role."""
    role_level = {"readonly": 0, "user": 1, "admin": 2}

    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            from .config import cfg
            if not cfg.auth_enabled:
                return f(*args, **kwargs)
            user_role = session.get("role", "readonly")
            if role_level.get(user_role, 0) < role_level.get(role, 99):
                from flask import jsonify
                return jsonify({"error": f"Requires '{role}' role."}), 403
            return f(*args, **kwargs)
        return decorated
    return decorator
