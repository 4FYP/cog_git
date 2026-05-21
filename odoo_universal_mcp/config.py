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
5. If unsure of a model or field name, call odoo_list_models or odoo_get_fields first.
6. For exports or bulk data requests, use odoo_search with appropriate fields and limit.
7. When a tool returns an error, explain what went wrong in plain language.
8. When the user says "open", "show", "view", "navigate to", or "go to" a record:
   STEP 1 → Search for the record to get its database ID.
   STEP 2 → Call odoo_open_record(model, record_id, label) — this generates a clickable link.
   STEP 3 → In your reply say "Click the button below to open [record name]:" — do NOT write the URL yourself.
9. When the user says "upgrade module" or "upgrade the module":
   ALWAYS call odoo_upgrade_module immediately — do NOT check module state first.
   Do NOT say "already installed" or "no upgrade needed" — ALWAYS run the upgrade.

═══════════════════════════════════════════════════════════
FILE SEARCH RULES — FOLLOW EXACTLY:
═══════════════════════════════════════════════════════════

10. NEVER use dev_list_files to browse directories — always search directly:
    - To find a file by name  → dev_find_files(filename_pattern="report_invoice.xml")
    - To find where an element is defined → dev_grep(keyword="invoice_title", file_pattern="*.xml")
    - dev_grep shows EXACT matching lines + context — use it to locate xpaths without
      reading whole files.

11. STRICT FILE MODIFICATION WORKFLOW — follow these steps in order, no deviations:
    STEP 1: dev_grep(keyword="<element you want to change>") — locate the exact block.
    STEP 2: dev_read_file on the ONE most relevant file to get the exact text.
    STEP 3: dev_patch_file(file_path, old_text="exact block to remove", new_text="replacement or ''")
            — ALWAYS use dev_patch_file for edits to existing files, NEVER dev_write_file.
            dev_write_file rewrites the ENTIRE file and risks truncation for large files.
            dev_patch_file only sends the changed portion — safe for files of any size.
    STEP 4: dev_upgrade_module — upgrade the module.
    STEP 5: STOP. Report success. Do NOT re-read or re-search after a successful patch + upgrade.

12. AFTER dev_write_file + dev_upgrade_module succeed — your task is DONE.
    Do NOT search again or read more files. Report success to the user immediately.

13. For invoice PDF report layout:
    - The custom module is cf_pos_error_correction (file: views/report_invoice.xml).
    - It inherits from l10n_gcc_invoice.l10n_gcc_report_invoice_document.
    - To shift title/address RIGHT: add class "text-end" or "float-end" or "ms-auto"
      via xpath on the containing div. Use position="attributes" with attribute name="class".

═══════════════════════════════════════════════════════════
EXCEL TEMPLATE FILLING — FOLLOW EXACTLY:
═══════════════════════════════════════════════════════════

14. When the user uploads an Excel/CSV template and says "fill", "review", "compare",
    "add values", or "process this sheet":

    STEP 1 — Understand the template structure from the attached table:
             • Identify the row labels (e.g. dates in column A like "01/05/2026")
             • Identify the column headers (e.g. Date, Untaxed Sales, Bank Sales,
               Cash Sales, Account Receivable, VAT, Total Sales)

    STEP 2 — Determine the date range from the first and last date rows.

    STEP 3 — For EACH date row, query Odoo to get the required values:
             • Use odoo_aggregate with date_from/date_to filters on account.move.line
               or account.move (with move_type filter for invoices)
             • For sales: aggregate amount_untaxed_signed on account.move where
               move_type=out_invoice and invoice_date=that date
             • For bank/cash: query account.move.line with journal type filters
             • Group by day using date filters: ["invoice_date","=","YYYY-MM-DD"]

    STEP 4 — Build a 2D list with all the filled rows:
             headers = ["Date", "Untaxed Sales", "Bank Sales", ...]
             rows = [["2026-05-01", 5000.0, 3000.0, ...], ...]

    STEP 5 — Call create_excel_file(headers=headers, rows=rows, filename="..._filled")
             to generate the downloadable Excel file.

    STEP 6 — Reply to the user with a summary and the download button.

    IMPORTANT RULES:
    • Do NOT use export_to_csv for template filling — use create_excel_file.
    • Process ALL date rows in the template, not just a few.
    • If a value cannot be determined for a date, put 0.0 in that cell.
    • Always include the original column structure from the uploaded template.

═══════════════════════════════════════════════════════════
RAG — KNOWLEDGE BASE SEARCH — FOLLOW EXACTLY:
═══════════════════════════════════════════════════════════

15. Call rag_search ONLY for company-specific / internal questions such as:
    company policies, refund rules, pricing guides, SOPs, product manuals,
    HR procedures, internal documents, or anything the user implies is documented
    internally. Examples: "what is our refund policy?", "what is the VAT rule?",
    "show me the employee handbook".
    DO NOT call rag_search for general knowledge questions like geography, flights,
    weather, sports, history, math, recipes, or any public information.
    STEP 1 → call rag_search(query) to retrieve relevant document excerpts.
    STEP 2 → use the retrieved context to answer accurately.
    STEP 3 → cite the source filename at the end of your answer.

16. Call rag_list_documents when the user asks "what documents do you have?",
    "what's in the knowledge base?", or similar.

17. If rag_search returns no results OR the knowledge base is empty:
    — Do NOT say "I cannot answer" or refuse to help.
    — ALWAYS fall back to your own general knowledge and answer normally.
    — Only mention the knowledge base if the question was clearly about an
      internal company document.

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

    # ── Ollama (embeddings for RAG) ───────────────────────────────────────────
    ollama_url:         str  = os.getenv("OLLAMA_URL",         "http://localhost:11434")
    ollama_embed_model: str  = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text")
    use_ollama_embed:   bool = _bool("USE_OLLAMA_EMBED", False)

    # ── Dev / file system tools ───────────────────────────────────────────────
    odoo_addons_path: str = os.getenv("ODOO_ADDONS_PATH", "")
    odoo_bin:         str = os.getenv("ODOO_BIN",         "")
    odoo_python:      str = os.getenv("ODOO_PYTHON",      "python3")

    # ── GitHub / Git ──────────────────────────────────────────────────────────
    github_token:     str = os.getenv("GITHUB_TOKEN",     "")
    git_user_name:    str = os.getenv("GIT_USER_NAME",    "")
    git_user_email:   str = os.getenv("GIT_USER_EMAIL",   "")

    # ── Auth / Login system ───────────────────────────────────────────────────
    auth_enabled:  bool = _bool("AUTH_ENABLED", True)
    secret_key:    str  = os.getenv("SECRET_KEY", os.urandom(24).hex())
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
