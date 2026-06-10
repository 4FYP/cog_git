"""python -m odoo_universal_mcp.deps_check"""
from .deps_check import check_all, format_report

if __name__ == "__main__":
    data = check_all()
    print(format_report(data))
    raise SystemExit(0 if data["ok"] else 1)
