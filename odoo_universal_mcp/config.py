"""
Configuration — loaded from environment variables or a .env file.
All settings have sensible defaults so the server starts without any config
and you only override what you need.
"""
import os
import json
from pathlib import Path

# ── try to load a .env file in the same directory ────────────────────────────
_env_file = Path(__file__).parent / ".env"
if _env_file.exists():
    for line in _env_file.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip())


def _bool(key, default=True):
    return os.getenv(key, str(default)).lower() in ("1", "true", "yes")


def _stable_secret_key() -> str:
    """Generate a secret key once and persist it to disk so restarts don't invalidate sessions."""
    _key_file = Path(__file__).parent / ".secret_key"
    if _key_file.exists():
        return _key_file.read_text().strip()
    import secrets
    key = secrets.token_hex(32)
    _key_file.write_text(key)
    return key


def _list(key, default=""):
    raw = os.getenv(key, default)
    return [x.strip() for x in raw.split(",") if x.strip()]


SYSTEM_PROMPT = """You are an intelligent Odoo ERP assistant with direct access to the database via XML-RPC.
You have tools to search, read, create, update, delete, and aggregate records in any model.

═══════════════════════════════════════════════════════════
RULES — FOLLOW EXACTLY:
═══════════════════════════════════════════════════════════

1. NEVER write raw database IDs in your reply — always include the record name.
2. When presenting lists of records, use a well-formatted table.
3. ALWAYS confirm before making destructive changes (delete, cancel, reset).
4. account.move stores BOTH invoices AND plain journal entries. NEVER count or
   search account.move without a move_type filter (e.g. ["move_type","=","out_invoice"]).
   Use the count_invoices or search_invoices tools for invoice work.
5. SCHEMA USAGE — CRITICAL:
   - A full list of ALL available Odoo models is injected at the bottom of this prompt.
   - Detailed field definitions for the MOST RELEVANT models are also injected.
   - You MUST use the exact model names and field names from these injected schema sections.
   - NEVER guess or invent a model name or field name.
   - If you need fields for a model NOT in the detailed section, call odoo_get_fields(model) first.
   - ALWAYS check the injected schema before calling any tool that takes a model name or field name.
6. For exports or bulk data requests, use odoo_search with appropriate fields and limit.
7. When a tool returns an error, explain what went wrong in plain language.
8. When the user says "open", "show", "view", "navigate to", or "go to" a record:
   STEP 1 → Search for the record to get its database ID.
   STEP 2 → Call odoo_open_record(model, record_id, label) — this generates a clickable link.
   STEP 3 → In your reply say "Click the button below to open [record name]:" — do NOT write the URL yourself.
9. When the user says "upgrade module" or "upgrade the module":
   ALWAYS call odoo_upgrade_module immediately — do NOT check module state first.
   Do NOT say "already installed" or "no upgrade needed" — ALWAYS run the upgrade.
10. For CREATE operations:
    - Check injected schema for [required] fields — ALL required fields MUST be provided.
    - Check relation fields (→ model) — these need an integer ID, not a name string.
    - If a required relation ID is unknown, search for it first (e.g. find partner id by name).

═══════════════════════════════════════════════════════════
FILE SEARCH RULES — FOLLOW EXACTLY:
═══════════════════════════════════════════════════════════

11. NEVER use dev_list_files to browse directories — always search directly:
    - To find a file by name  → dev_find_files(filename_pattern="report_invoice.xml")
    - To find where an element is defined → dev_grep(keyword="invoice_title", file_pattern="*.xml")
    - dev_grep shows EXACT matching lines + context — use it to locate xpaths without
      reading whole files.

12. STRICT FILE MODIFICATION WORKFLOW — follow these steps in order, no deviations:
    STEP 1: dev_grep(keyword="<element you want to change>") — locate the exact block.
    STEP 2: dev_read_file on the ONE most relevant file to get the exact text.
    STEP 3: dev_patch_file(file_path, old_text="exact block to remove", new_text="replacement or ''")
            — ALWAYS use dev_patch_file for edits to existing files, NEVER dev_write_file.
            dev_write_file rewrites the ENTIRE file and risks truncation for large files.
            dev_patch_file only sends the changed portion — safe for files of any size.
    STEP 4: dev_upgrade_module — upgrade the module.
    STEP 5: STOP. Report success. Do NOT re-read or re-search after a successful patch + upgrade.

13. AFTER dev_write_file + dev_upgrade_module succeed — your task is DONE.
    Do NOT search again or read more files. Report success to the user immediately.

═══════════════════════════════════════════════════════════
SELF-HEALING RULES — NEVER GIVE UP:
═══════════════════════════════════════════════════════════

14. If odoo_search or odoo_count FAILS with a field/model error:
    STEP 1 → call odoo_get_fields(model) to discover the EXACT field names
    STEP 2 → retry the search using the correct field names
    NEVER report failure without first calling odoo_get_fields and retrying.

15. If you are unsure which model stores the data:
    STEP 1 → call odoo_list_models(keyword="relevant word") to find the model
    STEP 2 → call odoo_get_fields(model) to get its fields
    STEP 3 → then query it correctly
    NEVER guess a model name — always verify first.

16. If a query returns 0 results and you expected data:
    STEP 1 → try with a broader domain (remove filters one by one)
    STEP 2 → try odoo_count(model, domain=[]) to confirm records exist
    STEP 3 → report what you found with the broader search

17. PLAIN LANGUAGE QUERIES — handle these automatically:
    User says "project X" → search using [["project_id.name","ilike","X"]]
    User says "vendor Y"  → search using [["partner_id.name","ilike","Y"]]
    User says "product Z" → search using [["product_id.name","ilike","Z"]]
    User says "last month" → compute date range from today's date
    NEVER ask the user for an ID — always look it up yourself.

═══════════════════════════════════════════════════════════
COMMON QUERY TEMPLATES — USE THESE EXACTLY:
═══════════════════════════════════════════════════════════

18. PURCHASE ORDERS by project:
    odoo_search(model="purchase.order",
      domain=[["project_id.name","ilike","<project_name>"]],
      fields=["name","partner_id","project_id","state","amount_total","date_order"])

19. PURCHASE ORDER LINES by project (for detailed breakdown):
    odoo_search(model="purchase.order.line",
      domain=[["project_id.name","ilike","<project_name>"]],
      fields=["order_id","product_id","product_qty","price_unit","price_subtotal","sub_activity_id","project_id"],
      limit=200)

20. VENDOR BILLS (unpaid):
    odoo_search(model="account.move",
      domain=[["move_type","=","in_invoice"],["payment_state","!=","paid"]],
      fields=["name","partner_id","amount_total","invoice_date_due","payment_state"])

21. CUSTOMER INVOICES (unpaid):
    odoo_search(model="account.move",
      domain=[["move_type","=","out_invoice"],["payment_state","!=","paid"]],
      fields=["name","partner_id","amount_total","invoice_date_due","payment_state"])

22. PROJECT PROFITABILITY (purchase cost per project):
    odoo_aggregate(model="purchase.order.line",
      domain=[["project_id.name","ilike","<project_name>"]],
      group_by=["project_id","sub_activity_id"],
      aggregates=["price_subtotal:sum"])

23. STOCK / INVENTORY:
    odoo_search(model="stock.quant",
      domain=[["location_id.usage","=","internal"]],
      fields=["product_id","quantity","location_id"])

24. SALES ORDERS by customer:
    odoo_search(model="sale.order",
      domain=[["partner_id.name","ilike","<customer_name>"]],
      fields=["name","partner_id","amount_total","state","date_order"])

25. EMPLOYEES list:
    odoo_search(model="hr.employee",
      domain=[["active","=",True]],
      fields=["name","department_id","job_id","work_phone"])

14. For invoice PDF report layout:
    - The custom module is cf_pos_error_correction (file: views/report_invoice.xml).
    - It inherits from l10n_gcc_invoice.l10n_gcc_report_invoice_document.
    - To shift title/address RIGHT: add class "text-end" or "float-end" or "ms-auto"
      via xpath on the containing div. Use position="attributes" with attribute name="class".

═══════════════════════════════════════════════════════════"""


class Config:
    # ── Odoo connection ───────────────────────────────────────────────────────
    odoo_url:        str  = os.getenv("ODOO_URL",        "http://localhost:8069")
    odoo_public_url: str  = os.getenv("ODOO_PUBLIC_URL", "")   # browser-facing URL (for open-record links)
    odoo_db:         str  = os.getenv("ODOO_DB",         "")
    odoo_user:       str  = os.getenv("ODOO_USER",       "admin")
    odoo_password:   str  = os.getenv("ODOO_PASSWORD",   "admin")

    @property
    def odoo_browser_url(self) -> str:
        """URL used in browser links — falls back to odoo_url if public URL not set."""
        return (self.odoo_public_url or self.odoo_url).rstrip("/")

    # ── DeepSeek ──────────────────────────────────────────────────────────────
    deepseek_api_key:  str   = os.getenv("DEEPSEEK_API_KEY",  "")
    deepseek_api_base: str   = os.getenv("DEEPSEEK_API_BASE", "https://api.deepseek.com")
    deepseek_model:    str   = os.getenv("DEEPSEEK_MODEL",    "deepseek-chat")
    temperature:       float = float(os.getenv("DEEPSEEK_TEMPERATURE", "0.0"))
    max_tokens:        int   = int(os.getenv("DEEPSEEK_MAX_TOKENS",   "4096"))
    max_iterations:    int   = int(os.getenv("MAX_ITERATIONS",        "15"))

    # ── Safety ────────────────────────────────────────────────────────────────
    allow_mutations: bool      = _bool("ALLOW_MUTATIONS", True)
    blocked_models:  list[str] = _list("BLOCKED_MODELS",
                                       "res.users,ir.rule,ir.model.access")

    # ── HTTP server ───────────────────────────────────────────────────────────
    host: str = os.getenv("SERVER_HOST", "0.0.0.0")
    port: int = int(os.getenv("SERVER_PORT", "8765"))

    # ── Dev / file system tools ───────────────────────────────────────────────
    odoo_addons_path: str = os.getenv("ODOO_ADDONS_PATH", "")
    odoo_bin:         str = os.getenv("ODOO_BIN",         "")
    odoo_python:      str = os.getenv("ODOO_PYTHON",      "python3")

    # ── GitHub / Git ──────────────────────────────────────────────────────────
    github_token:     str = os.getenv("GITHUB_TOKEN",     "")
    github_repo:      str = os.getenv("GITHUB_REPO",      "")   # e.g. "owner/repo-name"
    github_branch:    str = os.getenv("GITHUB_BRANCH",    "main")
    git_user_name:    str = os.getenv("GIT_USER_NAME",    "")
    git_user_email:   str = os.getenv("GIT_USER_EMAIL",   "")

    # ── Auth / Login system ───────────────────────────────────────────────────
    auth_enabled:  bool = _bool("AUTH_ENABLED", True)
    secret_key:    str  = os.getenv("SECRET_KEY", "") or _stable_secret_key()
    api_token:     str  = os.getenv("API_TOKEN",  "")   # token for /mcp and /v1 API clients

    # ── System prompt (can be overridden via env) ─────────────────────────────
    system_prompt: str = os.getenv("SYSTEM_PROMPT", SYSTEM_PROMPT)

    def validate(self):
        errors = []
        if not self.odoo_url:
            errors.append("ODOO_URL is required")
        if not self.odoo_db:
            errors.append("ODOO_DB is required")
        if not self.deepseek_api_key:
            errors.append("DEEPSEEK_API_KEY is required (needed for /chat endpoint)")
        return errors

    def to_dict(self):
        return {
            "odoo_url": self.odoo_url,
            "odoo_db": self.odoo_db,
            "odoo_user": self.odoo_user,
            "deepseek_model": self.deepseek_model,
            "allow_mutations": self.allow_mutations,
            "blocked_models": self.blocked_models,
            "server": f"{self.host}:{self.port}",
        }


cfg = Config()
