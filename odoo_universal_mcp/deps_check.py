"""Server dependency checker — run on deploy to match local environment."""
import importlib.util
import shutil
import sys


def _py(pkg: str) -> bool:
    return importlib.util.find_spec(pkg) is not None


def check_all() -> dict:
    """Return status dict for health endpoint and setup scripts."""
    items = {}

    for pkg, label in (
        ("flask", "flask"),
        ("requests", "requests"),
        ("gunicorn", "gunicorn"),
        ("PIL", "pillow"),
        ("paddleocr", "paddleocr"),
        ("paddle", "paddlepaddle"),
        ("openpyxl", "openpyxl"),
    ):
        items[label] = {"ok": _py(pkg), "type": "pip", "install": f"pip install {label}"}

    tess = shutil.which("paddleocr")
    items["paddleocr"] = {
        "ok": bool(tess),
        "type": "apt",
        "install": "pip install paddlepaddle paddleocr",
        "path": tess or "",
    }

    all_ok = all(v["ok"] for v in items.values())
    return {
        "ok": all_ok,
        "python": sys.version.split()[0],
        "items": items,
        "note": "LibreOffice is NOT required for this app.",
    }


def format_report(data: dict) -> str:
    lines = [f"Python {data['python']}", ""]
    for name, info in data["items"].items():
        mark = "OK" if info["ok"] else "MISSING"
        lines.append(f"  [{mark}] {name}")
        if not info["ok"]:
            lines.append(f"         → {info.get('install', '')}")
    lines.append("")
    lines.append(data["note"])
    if not data["ok"]:
        lines.append("")
        lines.append("Also set on server: GUNICORN_TIMEOUT=300")
        lines.append("If behind nginx: proxy_read_timeout 300s;")
    return "\n".join(lines)


if __name__ == "__main__":
    _data = check_all()
    print(format_report(_data))
    raise SystemExit(0 if _data["ok"] else 1)
