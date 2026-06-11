"""
Project management — stores per-user named Odoo DB + GitHub configurations.
Each project = one Odoo DB connection + one GitHub repo.
"""
from __future__ import annotations
import json
import threading
from datetime import datetime
from pathlib import Path

_FILE = Path(__file__).parent / "projects.json"
_lock = threading.Lock()


def _load() -> dict:
    if _FILE.exists():
        try:
            return json.loads(_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save(data: dict):
    _FILE.write_text(json.dumps(data, indent=2))


def get_projects(username: str) -> list:
    with _lock:
        return list(_load().get(username, []))


def get_active_project(username: str) -> dict | None:
    projects = get_projects(username)
    for p in projects:
        if p.get("active"):
            return p
    return projects[0] if projects else None


def save_project(username: str, project: dict) -> dict:
    """Add or update a project (matched by name). Sets it as active."""
    with _lock:
        data = _load()
        projects = data.get(username, [])
        name = project["name"]
        idx = next((i for i, p in enumerate(projects) if p["name"] == name), None)
        project.setdefault("created_at", datetime.utcnow().isoformat())
        for p in projects:
            p["active"] = False
        project["active"] = True
        if idx is not None:
            projects[idx].update(project)
        else:
            projects.append(project)
        data[username] = projects
        _save(data)
        return project


def update_active_project(username: str, fields: dict):
    """Merge fields into the currently active project."""
    with _lock:
        data = _load()
        projects = data.get(username, [])
        for p in projects:
            if p.get("active"):
                p.update(fields)
                break
        data[username] = projects
        _save(data)


def switch_project(username: str, name: str) -> dict | None:
    """Set a project as active and return it."""
    with _lock:
        data = _load()
        projects = data.get(username, [])
        found = None
        for p in projects:
            p["active"] = (p["name"] == name)
            if p["name"] == name:
                found = p
        data[username] = projects
        _save(data)
        return found


def delete_project(username: str, name: str):
    with _lock:
        data = _load()
        projects = [p for p in data.get(username, []) if p["name"] != name]
        if projects and not any(p.get("active") for p in projects):
            projects[0]["active"] = True
        data[username] = projects
        _save(data)
