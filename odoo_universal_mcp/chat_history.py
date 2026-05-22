"""
Persistent chat session history — stores session titles per user per project.
Actual message content stays in-memory (_sessions dict); only metadata is persisted.
"""
import json
import threading
from pathlib import Path

_FILE = Path(__file__).parent / "chat_sessions.json"
_lock = threading.Lock()
_MAX_PER_PROJECT = 50   # keep the last N sessions per project


def _load() -> dict:
    if _FILE.exists():
        try:
            return json.loads(_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save(data: dict):
    _FILE.write_text(json.dumps(data, indent=2))


def get_sessions(username: str, project: str) -> list:
    with _lock:
        return list(_load().get(username, {}).get(project, []))


def record_session(username: str, project: str, session_id: str, title: str, msg_count: int):
    """Add or update a session entry for this user+project."""
    with _lock:
        data = _load()
        user_data = data.setdefault(username, {})
        sessions  = user_data.setdefault(project, [])

        idx = next((i for i, s in enumerate(sessions) if s["id"] == session_id), None)
        entry = {"id": session_id, "title": title, "msgCount": msg_count}
        if idx is not None:
            sessions[idx] = entry
        else:
            sessions.insert(0, entry)   # newest first

        # Trim to max
        user_data[project] = sessions[:_MAX_PER_PROJECT]
        _save(data)


def delete_session(username: str, project: str, session_id: str):
    with _lock:
        data = _load()
        sessions = data.get(username, {}).get(project, [])
        data.setdefault(username, {})[project] = [
            s for s in sessions if s["id"] != session_id
        ]
        _save(data)


def rename_project_sessions(username: str, old_name: str, new_name: str):
    """Called when a project is renamed — moves its session history."""
    with _lock:
        data = _load()
        user_data = data.get(username, {})
        if old_name in user_data:
            user_data[new_name] = user_data.pop(old_name)
            _save(data)
