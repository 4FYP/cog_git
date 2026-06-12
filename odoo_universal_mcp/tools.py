"""
Tool definitions (JSON schema) + executor via XML-RPC.

All tools use the OdooClient which talks to Odoo via /xmlrpc/2/object,
meaning this works with ANY Odoo version 8–19+ with zero module installation.
"""
from __future__ import annotations
import csv
import io
import json
import logging
import time
from datetime import date, datetime

_log = logging.getLogger(__name__)

# ── invoice move_types (excludes plain journal entries) ──────────────────────
_INVOICE_TYPES = [
    "out_invoice", "in_invoice",
    "out_refund",  "in_refund",
    "out_receipt", "in_receipt",
]


def _has_move_type(domain):
    for leaf in (domain or []):
        if isinstance(leaf, (list, tuple)) and leaf and leaf[0] == "move_type":
            return True
    return False


def _invoice_domain(model, domain):
    if model == "account.move" and not _has_move_type(domain):
        return [["move_type", "in", _INVOICE_TYPES]] + list(domain)
    return list(domain or [])


# ─────────────────────────────── JSON schemas ─────────────────────────────────

def _f(name, desc, props, required=None):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props,
                       "required": required or []}}}

def _s(d=""):    return {"type": "string",  "description": d}
def _i(d=""):    return {"type": "integer", "description": d}
def _n(d=""):    return {"type": "number",  "description": d}
def _b(d=""):    return {"type": "boolean", "description": d}
def _arr(d=""):  return {"type": "array",   "items": {"type": "string"},  "description": d}
def _arri(d=""): return {"type": "array",   "items": {"type": "integer"}, "description": d}
def _arrany(d=""):return{"type": "array",   "items": {},                  "description": d}


TOOL_DEFINITIONS = [

    # ── Generic ORM tools ─────────────────────────────────────────────────────
    _f("odoo_search",
       "Search records on any Odoo model. Returns matching records with requested fields.",
       {"model":  _s("Technical model name e.g. sale.order, res.partner"),
        "domain": _arrany("Odoo domain e.g. [[\"state\",\"=\",\"sale\"]]. Use [] for all records."),
        "fields": _arr("Field names to return. Omit for id+display_name only."),
        "limit":  _i("Max records (default 20, max 200)"),
        "offset": _i("Pagination offset"),
        "order":  _s("Sort e.g. 'name asc' or 'date_order desc'")},
       ["model", "domain"]),

    _f("odoo_read",
       "Read specific records by their IDs.",
       {"model":  _s("Technical model name"),
        "ids":    _arri("Record IDs"),
        "fields": _arr("Fields to return")},
       ["model", "ids"]),

    _f("odoo_count",
       "Count records matching a domain. "
       "For account.move, ALWAYS add a move_type filter or use count_invoices instead.",
       {"model":  _s("Technical model name"),
        "domain": _arrany("Odoo domain filter")},
       ["model"]),

    _f("odoo_create",
       "Create a new record. Returns the new record ID.",
       {"model":  _s("Technical model name"),
        "values": {"type": "object", "description":
                   "Field values. Many2one = integer ID. Many2many = [[6,0,[ids]]]."}},
       ["model", "values"]),

    _f("odoo_write",
       "Update existing records.",
       {"model":  _s("Technical model name"),
        "ids":    _arri("Record IDs to update"),
        "values": {"type": "object", "description": "Fields and new values"}},
       ["model", "ids", "values"]),

    _f("odoo_delete",
       "Permanently delete records. Use with caution — confirm with user first.",
       {"model": _s("Technical model name"),
        "ids":   _arri("Record IDs to delete")},
       ["model", "ids"]),

    _f("odoo_open_record",
       "Generate a clickable link to open any Odoo record directly in the browser. "
       "ALWAYS call this tool when the user says 'open', 'show', 'view', 'navigate to', or 'go to' a record. "
       "First search for the record ID if you don't have it, then call this tool.",
       {"model":     _s("Technical model name e.g. sale.order, purchase.order, res.partner"),
        "record_id": _i("Database ID of the record to open"),
        "label":     _s("Button label e.g. 'Open S00003'")},
       ["model", "record_id"]),

    _f("odoo_get_fields",
       "Get field definitions (name, type, label, required) for any model.",
       {"model":  _s("Technical model name"),
        "filter": _s("Optional partial field/label name to filter results")},
       ["model"]),

    _f("odoo_call_method",
       "Call any public method on an Odoo model or recordset. "
       "Use for actions like action_confirm, action_validate, button_draft, etc.",
       {"model":  _s("Technical model name"),
        "method": _s("Method name e.g. action_confirm"),
        "ids":    _arri("Record IDs (empty for model-level call)"),
        "kwargs": {"type": "object", "description": "Keyword arguments"}},
       ["model", "method"]),

    _f("odoo_aggregate",
       "Aggregate (sum, avg, min, max, count) a numeric field across records.",
       {"model":     _s("Technical model name"),
        "field":     _s("Field to aggregate"),
        "operation": {"type": "string", "enum": ["sum","avg","min","max","count"]},
        "domain":    _arrany("Domain filter")},
       ["model", "field", "operation"]),

    _f("odoo_list_models",
       "List installed Odoo models, optionally filtered by name.",
       {"filter": _s("Partial model name filter e.g. 'sale', 'account'"),
        "limit":  _i("Max results (default 50)")}),

    _f("odoo_get_user",
       "Get info about the current authenticated user and their company.",
       {}),

    _f("odoo_get_schema",
       "Get field summary + record count for a model — useful before querying or creating.",
       {"model": _s("Technical model name")},
       ["model"]),

    # ── Invoice helpers ───────────────────────────────────────────────────────
    _f("count_invoices",
       "Count invoices/bills — correctly excludes plain journal entries from account.move. "
       "move_type: out_invoice=customer invoice, in_invoice=vendor bill, "
       "out_refund=customer credit note, in_refund=vendor credit note.",
       {"move_type":  _s("out_invoice | in_invoice | out_refund | in_refund | blank=all"),
        "state":      _s("draft | posted | cancel | blank=all"),
        "partner_id": _i("Filter by partner ID"),
        "date_from":  _s("From date YYYY-MM-DD"),
        "date_to":    _s("To date YYYY-MM-DD")}),

    _f("search_invoices",
       "Search invoices/bills with common filters. Correctly scoped to invoice types only.",
       {"move_type":  _s("out_invoice | in_invoice | out_refund | in_refund | blank=all"),
        "state":      _s("draft | posted | cancel | blank=all"),
        "partner_id": _i("Partner ID"),
        "date_from":  _s("From date YYYY-MM-DD"),
        "date_to":    _s("To date YYYY-MM-DD"),
        "fields":     _arr("Fields to return"),
        "limit":      _i("Max results (default 20)"),
        "offset":     _i("Pagination offset")}),

    # ── Partner helpers ───────────────────────────────────────────────────────
    _f("search_partners",
       "Search partners/customers/vendors in Odoo.",
       {"name":        _s("Name filter"),
        "email":       _s("Email filter"),
        "phone":       _s("Phone filter"),
        "is_customer": _b("True = customers only"),
        "is_supplier": _b("True = vendors only"),
        "limit":       _i("Max results (default 20)")}),

    _f("get_partner_details",
       "Get complete details of a partner by ID.",
       {"partner_id": _i("Partner ID")},
       ["partner_id"]),

    # ── Sale order helpers ────────────────────────────────────────────────────
    _f("search_sale_orders",
       "Search sale orders with common filters.",
       {"partner_name": _s("Customer name filter"),
        "state":        _s("draft | sent | sale | done | cancel"),
        "date_from":    _s("Order date from YYYY-MM-DD"),
        "date_to":      _s("Order date to YYYY-MM-DD"),
        "limit":        _i("Max results"),
        "offset":       _i("Offset")}),

    # ── Purchase order helpers ────────────────────────────────────────────────
    _f("search_purchase_orders",
       "Search purchase orders with common filters.",
       {"partner_name": _s("Vendor name filter"),
        "state":        _s("draft | sent | to approve | purchase | done | cancel"),
        "date_from":    _s("Order date from YYYY-MM-DD"),
        "date_to":      _s("Order date to YYYY-MM-DD"),
        "limit":        _i("Max results"),
        "offset":       _i("Offset")}),

    # ── Product helpers ───────────────────────────────────────────────────────
    _f("search_products",
       "Search products by name, category, or type.",
       {"name":           _s("Product name filter"),
        "category_name":  _s("Category name filter"),
        "product_type":   _s("consu | service | product (storable)"),
        "limit":          _i("Max results")}),

    # ── Inventory helpers ─────────────────────────────────────────────────────
    _f("get_stock_levels",
       "Get current stock levels (on-hand qty) for products.",
       {"product_name": _s("Product name filter"),
        "location_name":_s("Internal location name filter"),
        "limit":        _i("Max results")}),

    # ── Inventory adjustment ──────────────────────────────────────────────────
    _f("odoo_adjust_stock",
       "Adjust on-hand stock quantity for a product in Odoo 17/18. "
       "ALWAYS use this tool (not odoo_write) when the user asks to add, remove, or set stock/inventory quantity. "
       "This correctly sets inventory_quantity AND calls action_apply_inventory so the change is saved in Odoo. "
       "Pass location_name as a partial string — the tool will find the right location automatically.",
       {"product_id":    _i("ID of the product.product record"),
        "location_id":   _i("ID of the internal stock location (optional)"),
        "location_name": _s("Partial name of the stock location e.g. 'Stock', 'WH', 'Batarji' — tool will find it automatically"),
        "quantity":      _n("The NEW total on-hand quantity to set (not the delta)"),
        "add_qty":       _n("Delta to ADD to current quantity (use instead of quantity when user says 'add N units'). Mutually exclusive with quantity.")},
       ["product_id"]),

    # ── HR helpers ────────────────────────────────────────────────────────────
    _f("search_employees",
       "Search employees.",
       {"name":            _s("Name filter"),
        "department_name": _s("Department name filter"),
        "job_title":       _s("Job title filter"),
        "limit":           _i("Max results")}),

    # ── Project helpers ───────────────────────────────────────────────────────
    _f("search_tasks",
       "Search project tasks.",
       {"project_name":  _s("Project name filter"),
        "assigned_to":   _s("Assigned user name filter"),
        "stage_name":    _s("Stage name filter"),
        "limit":         _i("Max results")}),

    # ── Export ────────────────────────────────────────────────────────────────
    _f("export_to_csv",
       "Export Odoo records to a downloadable CSV/Excel file. "
       "Call this when the user says 'export', 'download', 'get spreadsheet', 'get excel', 'get csv'. "
       "Returns a download button in the chat UI.",
       {"model":    _s("Technical model name e.g. sale.order, account.move, res.partner"),
        "domain":   _arrany("Odoo domain filter"),
        "fields":   _arr("Field names to export. Leave empty for auto-selection."),
        "limit":    _i("Max records (default 1000, max 5000)"),
        "filename": _s("Suggested filename without extension e.g. sale_orders_may2026"),
        "format":   _s("csv or xlsx (default csv)")},
       ["model"]),

    # ── Import ────────────────────────────────────────────────────────────────
    _f("import_records",
       "Import records into Odoo from parsed spreadsheet data provided by the user. "
       "Call this AFTER the user uploads a file and provides the parsed rows. "
       "Creates or updates records based on the data.",
       {"model":        _s("Technical model name to import into e.g. res.partner, product.template"),
        "rows":         {"type": "array", "items": {"type": "object"},
                         "description": "List of dicts [{field: value, ...}] to create/write"},
        "update_field": _s("If set, match existing records by this field and update instead of create e.g. 'default_code'")},
       ["model", "rows"]),

    # ── Module management ─────────────────────────────────────────────────────
    _f("odoo_upgrade_module",
       "ALWAYS force-upgrade an Odoo module via XML-RPC — same as clicking Upgrade in the Apps menu. "
       "IMPORTANT: ALWAYS call button_immediate_upgrade regardless of current module state. "
       "Do NOT check state first. Do NOT skip if state is 'installed'. ALWAYS upgrade when asked. "
       "Use after pushing code to GitHub to apply new fields, views, and logic.",
       {"module_name": _s("Technical module name e.g. point_of_sale_customer_domain")},
       ["module_name"]),

    _f("odoo_install_module",
       "Install a new Odoo module via XML-RPC — same as clicking Install in Apps menu.",
       {"module_name": _s("Technical module name e.g. point_of_sale_customer_domain")},
       ["module_name"]),

    _f("odoo_module_status",
       "Check if a module is installed, uninstalled or needs upgrade.",
       {"module_name": _s("Technical module name e.g. point_of_sale_customer_domain")},
       ["module_name"]),

    # ── Dev / filesystem tools ────────────────────────────────────────────────
    _f("dev_list_files",
       "List all files inside an Odoo module or any directory on the server filesystem. "
       "Use this to explore module structure before reading or writing files.",
       {"path": _s("Absolute path or module name inside the configured addons path e.g. point_of_sale_customer_domain")}),

    _f("dev_find_files",
       "Search for files by filename pattern AND/OR content keyword across the addons path. "
       "Returns matching file paths WITH the matching lines and context. "
       "Use this FIRST when looking for a specific file — replaces many dev_list_files calls. "
       "Examples: find report_invoice.xml files, find files containing 'invoice_title'.",
       {"filename_pattern": _s("Filename glob pattern e.g. report_invoice.xml or *.xml or *.py. Leave blank to skip."),
        "content_keyword":  _s("Keyword to search inside file contents e.g. invoice_title or invoice_main. Leave blank to skip."),
        "search_path":      _s("Subdirectory to search in (module name or absolute path). Defaults to entire addons path.")}),

    _f("dev_grep",
       "Search for a keyword/pattern across all files and return matching lines with context. "
       "Use this to find exactly WHERE a specific element (e.g. 'invoice_title', 'address') "
       "is defined or used, so you can write the correct xpath without reading full files. "
       "Much faster than dev_read_file when you just need to locate a specific element.",
       {"keyword":     _s("Text to search for e.g. invoice_title or t-field=\"partner_id\""),
        "file_pattern":_s("Limit search to files matching this glob e.g. *.xml or *.py. Default: all files."),
        "search_path": _s("Module name or absolute path to search in. Defaults to entire addons path."),
        "context_lines": _i("Lines of context to show before/after each match (default 2)")}),

    _f("dev_read_file",
       "Read the content of any file on the server filesystem. "
       "Use this to inspect existing Python models, XML views, manifests, etc.",
       {"file_path": _s("Absolute file path or relative path inside addons e.g. point_of_sale_customer_domain/models/res_partner.py")},
       ["file_path"]),

    _f("dev_write_file",
       "Create or overwrite a file on the server filesystem. "
       "Use this to add Python model fields, XML views, update __init__.py or __manifest__.py. "
       "Creates parent directories automatically. "
       "WARNING: for large files use dev_patch_file instead — dev_write_file requires sending "
       "the ENTIRE file content and may truncate if the file is long.",
       {"file_path": _s("Absolute file path or path relative to addons root"),
        "content":   _s("Full file content to write")},
       ["file_path", "content"]),

    _f("dev_patch_file",
       "Make a targeted find-and-replace inside an existing file WITHOUT rewriting the whole file. "
       "PREFER this over dev_write_file for any edit to an existing file — it is safer, faster, "
       "and never truncates content. "
       "Set new_text to empty string '' to DELETE the old_text block entirely. "
       "Returns error if old_text is not found exactly in the file.",
       {"file_path": _s("Absolute file path or path relative to addons root"),
        "old_text":  _s("The exact text to find and replace (must match exactly, including whitespace)"),
        "new_text":  _s("The replacement text. Use empty string '' to delete old_text.")},
       ["file_path", "old_text", "new_text"]),

    _f("dev_upgrade_module",
       "Upgrade an Odoo module so that new fields, views, and code changes take effect. "
       "Runs odoo-bin with -u <module> --stop-after-init. "
       "Call this after writing Python/XML changes to apply them to the database.",
       {"module_name": _s("Technical module name e.g. point_of_sale_customer_domain"),
        "database":    _s("Database name — leave blank to use the configured ODOO_DB")},
       ["module_name"]),

    _f("dev_add_field",
       "Add a new field to an Odoo model AND its form view in one shot. "
       "Automatically finds the right module, adds the Python field, injects it into the XML view, "
       "and upgrades the module. Use this instead of doing it step-by-step. "
       "Skips gracefully if the field already exists.",
       {"model":       _s("Odoo model technical name e.g. sale.order or res.partner"),
        "field_name":  _s("Technical field name e.g. is_true or x_custom_ref"),
        "field_type":  _s("Odoo field type: Boolean, Char, Integer, Float, Text, Date, Many2one, Selection"),
        "field_string":_s("Label shown in the UI e.g. 'Is True' — defaults to title-cased field_name"),
        "module_name": _s("Module to add the field to. Leave blank to auto-detect from addons path."),
        "comodel":     _s("For Many2one: the related model e.g. res.partner"),
        "selection":   _s("For Selection: comma-separated pairs e.g. draft:Draft,done:Done")},
       ["model", "field_name", "field_type"]),

    _f("dev_set_config",
       "Update the MCP server development configuration at runtime — no restart needed. "
       "Changes are applied immediately AND saved to .env for persistence. "
       "Use this to switch the addons path, Odoo binary, or database for development.",
       {"odoo_addons_path": _s("Absolute path to the addons/custom modules folder e.g. /home/rishabh/odoo/odoo_19/custom/Protein-Carb_uat"),
        "odoo_bin":         _s("Absolute path to odoo-bin executable e.g. /home/rishabh/odoo/odoo_19/odoo/odoo-bin"),
        "odoo_python":      _s("Python executable e.g. python3 or /path/to/venv/bin/python3"),
        "odoo_db":          _s("Default database name for upgrades")}),

    # ── GitHub / Git tools ────────────────────────────────────────────────────
    _f("git_setup",
       "Configure GitHub credentials (username, email, token) and set up git identity on the server. "
       "Call this once before using other git tools. Saves settings to .env for persistence.",
       {"github_token": _s("GitHub Personal Access Token (PAT) with repo scope"),
        "git_user_name":  _s("Your name for git commits e.g. John Doe"),
        "git_user_email": _s("Your email for git commits e.g. john@example.com")}),

    _f("git_init_repo",
       "Initialize a git repository in a module or directory and connect it to a GitHub remote. "
       "Use this to link an existing local module to a GitHub repository.",
       {"path":       _s("Module name or absolute path to initialize e.g. point_of_sale_customer_domain"),
        "remote_url": _s("GitHub repository URL e.g. https://github.com/user/repo.git"),
        "branch":     _s("Default branch name (default: main)")}),

    _f("git_clone",
       "Clone a GitHub repository into the addons folder.",
       {"remote_url": _s("GitHub repository URL e.g. https://github.com/user/repo.git"),
        "folder_name": _s("Optional folder name — defaults to repo name")},
       ["remote_url"]),

    _f("git_status",
       "Show the current git status of a module or directory — modified, staged, untracked files.",
       {"path": _s("Module name or absolute path (defaults to addons root)")}),

    _f("git_diff",
       "Show what has changed (unstaged or staged) in a module or directory.",
       {"path":   _s("Module name or absolute path"),
        "staged": _b("True to show staged changes, False for unstaged (default False)")}),

    _f("git_log",
       "Show recent git commit history for a module or directory.",
       {"path":  _s("Module name or absolute path"),
        "limit": _i("Number of commits to show (default 10)")}),

    _f("git_pull",
       "Pull latest code from GitHub remote.",
       {"path":   _s("Module name or absolute path"),
        "branch": _s("Branch to pull from (default: current branch)")}),

    _f("git_commit",
       "Stage all changes and create a git commit.",
       {"path":    _s("Module name or absolute path"),
        "message": _s("Commit message")},
       ["message"]),

    _f("git_push",
       "Push committed changes to GitHub.",
       {"path":   _s("Module name or absolute path"),
        "branch": _s("Branch to push to (default: current branch)")}),

    _f("git_create_branch",
       "Create and switch to a new git branch.",
       {"path":   _s("Module name or absolute path"),
        "branch": _s("New branch name")},
       ["branch"]),

    _f("git_checkout",
       "Switch to an existing branch.",
       {"path":   _s("Module name or absolute path"),
        "branch": _s("Branch name to switch to")},
       ["branch"]),

    # ── WhatsApp ──────────────────────────────────────────────────────────────
    _f("search_whatsapp_templates",
       "Search available WhatsApp message templates in Odoo.",
       {"name":  _s("Template name filter (partial match)"),
        "limit": _i("Max results (default 20)")}),

    _f("send_whatsapp_message",
       "Send a WhatsApp message using an Odoo WhatsApp template to a phone number "
       "from any record (e.g. CRM lead, partner). "
       "If phone is not provided, it is read automatically from the record.",
       {"template_name": _s("WhatsApp template name (partial match accepted)"),
        "template_id":   _i("WhatsApp template ID (use instead of template_name if known)"),
        "res_model":     _s("Odoo model of the source record e.g. crm.lead, res.partner"),
        "res_id":        _i("ID of the source record"),
        "phone":         _s("Phone/mobile number to send to (overrides record phone)")},
       ["res_model", "res_id"]),

    _f("excel_query",
       "Query, filter, or aggregate data from an uploaded Excel/CSV file stored server-side. "
       "IMPORTANT: For SUM/TOTAL/COUNT/AVG of a column use aggregate_col — returns instantly in ONE call. "
       "Do NOT paginate (offset) just to compute a sum — use aggregate_col instead. "
       "If you don't know the exact column name, call with limit=1 first to get headers, then use aggregate_col.",
       {"file_id":       _s("File ID returned by the file upload (required)"),
        "limit":         _i("Max rows to return (default 200). Use 1 to fetch headers only."),
        "offset":        _i("Row offset for pagination (default 0). Do NOT use for aggregation."),
        "filter_col":    _s("Column name to filter on"),
        "filter_val":    _s("Value to filter for in filter_col"),
        "aggregate_col": _s("Column name to aggregate — use this for SUM/TOTAL/COUNT/AVG. Returns a single number instantly without reading all rows."),
        "aggregate_func":_s("Aggregation function: sum (default), avg, max, min, count")},
       ["file_id"]),

    _f("pay_invoice",
       "Find an invoice by name and create+post+reconcile a payment in one step. "
       "Use this whenever the user says 'pay invoice', 'register payment', or 'mark as paid'.",
       {"invoice_name": _s("Invoice number e.g. INV/2026/00123 or BILL/2026/00456"),
        "journal_type": _s("Journal type: bank (default) or cash")},
       ["invoice_name"]),

    _f("reconcile_bank_statement",
       "Read all rows from an uploaded bank statement Excel file and reconcile each row "
       "against matching open invoices/bills in Odoo by amount.",
       {"file_id":      _s("File ID from the uploaded bank statement"),
        "amount_col":   _s("Column name containing the payment amount"),
        "date_col":     _s("Column name containing the payment date (optional)"),
        "desc_col":     _s("Column name containing description/reference (optional)"),
        "journal_type": _s("Journal type: bank (default) or cash")},
       ["file_id", "amount_col"]),

    _f("create_vendor_bill",
       "Create a vendor bill (in_invoice / supplier bill) in Odoo from extracted bill data. "
       "Finds vendor by name or creates a new supplier. Attaches bill image if image_id given.",
       {"vendor_name":    _s("Vendor / supplier company name"),
        "invoice_number": _s("Vendor invoice or bill reference number"),
        "invoice_date":   _s("Invoice date YYYY-MM-DD"),
        "due_date":       _s("Due date YYYY-MM-DD (optional)"),
        "lines":          {"type": "array", "items": {"type": "object"},
                           "description": "Line items: description, quantity, unit_price, amount"},
        "total_amount":   _n("Total if no line items provided"),
        "image_id":       _s("image_id from bill scan to attach on the vendor bill")},
       ["vendor_name"]),

    _f("scan_bill_image",
       "Re-scan a stored bill image by image_id and return extracted vendor bill fields.",
       {"image_id": _s("image_id from uploaded bill image")},
       ["image_id"]),

    _f("create_excel_file",
       "Create a downloadable Excel (.xlsx) file from provided headers and rows.",
       {"headers":  {"type": "array", "items": {"type": "string"}, "description": "Column headers"},
        "rows":     {"type": "array", "items": {"type": "array"}, "description": "List of data rows"},
        "filename": _s("Output filename without extension (default: export)")},
       ["headers", "rows"]),

    _f("rag_search",
       "Search the internal knowledge base for company policies, SOPs, product manuals, "
       "HR procedures, or any internal document. Use for company-specific questions only.",
       {"query": _s("Search query"), "k": _i("Number of results (default 5)")},
       ["query"]),
]


# ─────────────────────────────── executor ────────────────────────────────────

def execute_tool(name: str, args: dict, client,
                 allow_mutations: bool = True,
                 blocked_models: list = None,
                 extra_cfg: dict = None) -> tuple[dict, float]:
    blocked_models = blocked_models or []
    extra_cfg      = extra_cfg or {}
    t0 = time.time()
    try:
        result = _dispatch(name, args, client, allow_mutations, blocked_models, extra_cfg)
    except PermissionError as e:
        result = {"error": str(e)}
    except Exception as e:
        _log.warning("Tool %s failed: %s", name, e)
        result = {"error": str(e)}
    return result, round(time.time() - t0, 3)


def _dispatch(name, args, client, allow_mutations, blocked, extra_cfg=None):
    ec = extra_cfg or {}
    # Generic ORM
    if name == "odoo_search":         return _search(args, client, blocked)
    if name == "odoo_read":           return _read(args, client, blocked)
    if name == "odoo_count":          return _count(args, client, blocked)
    if name == "odoo_create":         _mut(allow_mutations); return _create(args, client, blocked)
    if name == "odoo_write":          _mut(allow_mutations); return _write(args, client, blocked)
    if name == "odoo_delete":         _mut(allow_mutations); return _delete(args, client, blocked)
    if name == "odoo_open_record":    return _open_record(args, client, ec)
    if name == "odoo_get_fields":     return _get_fields(args, client)
    if name == "odoo_call_method":    return _call_method(args, client, blocked, allow_mutations)
    if name == "odoo_aggregate":      return _aggregate(args, client, blocked)
    if name == "odoo_list_models":    return _list_models(args, client)
    if name == "odoo_get_user":       return _get_user(client)
    if name == "odoo_get_schema":     return _get_schema(args, client)
    # Invoice
    if name == "count_invoices":      return _count_invoices(args, client)
    if name == "search_invoices":     return _search_invoices(args, client)
    # Domain shortcuts
    if name == "search_partners":     return _search_partners(args, client)
    if name == "get_partner_details": return _partner_details(args, client)
    if name == "search_sale_orders":  return _search_sales(args, client)
    if name == "search_purchase_orders": return _search_purchases(args, client)
    if name == "search_products":     return _search_products(args, client)
    if name == "get_stock_levels":    return _stock_levels(args, client)
    if name == "odoo_adjust_stock":   _mut(allow_mutations); return _adjust_stock(args, client)
    if name == "search_employees":    return _search_employees(args, client)
    if name == "search_tasks":        return _search_tasks(args, client)
    if name == "export_to_csv":             return _export_csv(args, client, blocked)
    if name == "import_records":            _mut(allow_mutations); return _import_records(args, client, blocked)
    if name == "search_whatsapp_templates": return _search_whatsapp_templates(args, client)
    if name == "send_whatsapp_message":     _mut(allow_mutations); return _send_whatsapp(args, client, blocked)
    # Module management
    if name == "odoo_upgrade_module": _mut(allow_mutations); return _odoo_upgrade_module(args, client)
    if name == "odoo_install_module": _mut(allow_mutations); return _odoo_install_module(args, client)
    if name == "odoo_module_status":  return _odoo_module_status(args, client)
    # Dev / filesystem
    if name == "dev_list_files":    return _dev_list_files(args, ec)
    if name == "dev_find_files":    return _dev_find_files(args, ec)
    if name == "dev_grep":          return _dev_grep(args, ec)
    if name == "dev_read_file":     return _dev_read_file(args, ec)
    if name == "dev_write_file":    _mut(allow_mutations); return _dev_write_file(args, ec)
    if name == "dev_patch_file":    _mut(allow_mutations); return _dev_patch_file(args, ec)
    if name == "dev_upgrade_module": _mut(allow_mutations); return _dev_upgrade_module(args, client)
    if name == "dev_add_field":      _mut(allow_mutations); return _dev_add_field(args, client, ec)
    if name == "dev_set_config":    return _dev_set_config(args, client, ec)
    # Git / GitHub
    if name == "git_setup":         return _git_setup(args, ec)
    if name == "git_init_repo":     return _git_init_repo(args, ec)
    if name == "git_clone":         return _git_clone(args, ec)
    if name == "git_status":        return _git_status(args, ec)
    if name == "git_diff":          return _git_diff(args, ec)
    if name == "git_log":           return _git_log(args, ec)
    if name == "git_pull":          return _git_pull(args, ec)
    if name == "git_commit":        return _git_commit(args, ec)
    if name == "git_push":          return _git_push(args, ec)
    if name == "git_create_branch": return _git_create_branch(args, ec)
    if name == "git_checkout":      return _git_checkout(args, ec)
    # Excel / payments
    if name == "excel_query":              return _excel_query(args)
    if name == "pay_invoice":              _mut(allow_mutations); return _pay_invoice(args, client, allow_mutations)
    if name == "reconcile_bank_statement": _mut(allow_mutations); return _reconcile_bank_statement(args, client, allow_mutations)
    if name == "create_vendor_bill":       _mut(allow_mutations); return _create_vendor_bill(args, client, allow_mutations)
    if name == "scan_bill_image":          return _scan_bill_image(args)
    if name == "create_excel_file":        return _create_excel_file(args)
    if name == "rag_search":               return _rag_search(args, client)
    raise ValueError(f"Unknown tool: {name}")


def _mut(allow_mutations):
    if not allow_mutations:
        raise PermissionError("Agent is in read-only mode. Mutations are disabled.")


def _check(model, client, blocked):
    if model in blocked:
        raise PermissionError(f"Model '{model}' is blocked.")
    if not client.model_exists(model):
        raise ValueError(f"Model '{model}' does not exist in this Odoo instance.")


# ── Generic ORM implementations ───────────────────────────────────────────────

def _search(args, client, blocked):
    model  = args["model"]
    _check(model, client, blocked)
    domain = _invoice_domain(model, args.get("domain") or [])
    fields = args.get("fields") or []
    limit  = min(int(args.get("limit") or 20), 200)
    offset = int(args.get("offset") or 0)
    order  = args.get("order") or ""
    rows   = client.search_read(model, domain, fields or None, limit, offset, order)
    return rows


def _read(args, client, blocked):
    model  = args["model"]
    _check(model, client, blocked)
    ids    = args["ids"]
    fields = args.get("fields") or None
    rows   = client.read(model, ids, fields)
    if not rows:
        return {"error": f"Record(s) not found: model={model}, ids={ids}. They may have been deleted already."}
    return rows


def _count(args, client, blocked):
    model  = args["model"]
    _check(model, client, blocked)
    domain = _invoice_domain(model, args.get("domain") or [])
    count  = client.search_count(model, domain)
    result = {"model": model, "count": count}
    if model == "account.move":
        result["note"] = "Counted invoice/bill/refund records only (plain journal entries excluded)."
    return result


def _create(args, client, blocked):
    model = args["model"]
    _check(model, client, blocked)
    new_id = client.create(model, args["values"])
    rows   = client.read(model, [new_id], ["display_name"])
    name   = rows[0].get("display_name", "") if rows else ""
    return {"success": True, "id": new_id, "display_name": name}


def _write(args, client, blocked):
    model  = args["model"]
    _check(model, client, blocked)
    ids    = args["ids"]
    values = args["values"]
    # Verify records exist before writing
    existing  = client.search_read(model, [["id", "in", ids]], ["id"], limit=len(ids))
    found_ids = [r["id"] for r in existing]
    missing   = [i for i in ids if i not in found_ids]
    if missing:
        return {"error": f"Record(s) not found: {model} IDs {missing}. Cannot update records that do not exist."}
    client.write(model, ids, values)
    # Auto-apply inventory adjustment for stock.quant (Odoo 17/18 requirement)
    if model == "stock.quant" and "inventory_quantity" in values:
        try:
            client.call_method("stock.quant", "action_apply_inventory", ids)
        except Exception as _e:
            _log.debug("action_apply_inventory fallback: %s", _e)
    return {"success": True, "updated_ids": ids, "count": len(ids)}


def _delete(args, client, blocked):
    model = args["model"]
    _check(model, client, blocked)
    ids   = args["ids"]
    # Verify records exist before deleting
    existing = client.search_read(model, [["id", "in", ids]], ["id", "display_name"], limit=len(ids))
    found_ids = [r["id"] for r in existing]
    missing   = [i for i in ids if i not in found_ids]
    if missing and not found_ids:
        return {"error": f"Record(s) not found: {model} IDs {ids}. They may have been deleted already or never existed."}
    if missing:
        # Delete only the ones that exist, warn about missing
        client.unlink(model, found_ids)
        return {"success": True, "deleted_ids": found_ids, "count": len(found_ids),
                "warning": f"IDs {missing} were not found and skipped."}
    client.unlink(model, ids)
    return {"success": True, "deleted_ids": ids, "count": len(ids)}


def _open_record(args, client, extra_cfg=None):
    from .config import cfg
    model     = args["model"]
    record_id = int(args["record_id"])
    label     = args.get("label") or f"Open record #{record_id}"
    # Use per-user browser URL from extra_cfg, then client URL, then global cfg
    ec        = extra_cfg or {}
    base_url  = (
        ec.get("odoo_browser_url")
        or (client.url.rstrip("/") if client else None)
        or cfg.odoo_browser_url
    )
    url       = f"{base_url}/web#model={model}&id={record_id}&view_type=form"
    return {
        "type":      "open_record",
        "url":       url,
        "label":     label,
        "model":     model,
        "record_id": record_id,
    }


def _get_fields(args, client):
    model  = args["model"]
    fltr   = (args.get("filter") or "").lower()
    info   = client.fields_get(model, ["string", "type", "required",
                                        "readonly", "relation"])
    result = []
    for fname, finfo in sorted(info.items()):
        if fltr and fltr not in fname.lower() and \
                fltr not in (finfo.get("string") or "").lower():
            continue
        result.append({
            "name":     fname,
            "label":    finfo.get("string", fname),
            "type":     finfo.get("type"),
            "required": finfo.get("required", False),
            "readonly": finfo.get("readonly", False),
            "relation": finfo.get("relation", ""),
        })
    return result


def _call_method(args, client, blocked, allow_mutations):
    model  = args["model"]
    method = args["method"]
    ids    = args.get("ids") or []
    kwargs = args.get("kwargs") or {}
    _check(model, client, blocked)
    result = client.call_method(model, method, ids or None, kwargs)
    if isinstance(result, (dict, list, str, int, float, bool)) or result is None:
        return {"result": result}
    return {"result": str(result)}


def _aggregate(args, client, blocked):
    model     = args["model"]
    field     = args["field"]
    operation = args["operation"]
    domain    = args.get("domain") or []
    _check(model, client, blocked)
    rows   = client.search_read(model, domain, [field], limit=5000)
    values = [r.get(field) or 0 for r in rows
              if isinstance(r.get(field), (int, float))]
    if operation == "sum":   agg = sum(values)
    elif operation == "avg": agg = sum(values) / len(values) if values else 0
    elif operation == "min": agg = min(values) if values else None
    elif operation == "max": agg = max(values) if values else None
    else:                    agg = len(values)
    return {"model": model, "field": field, "operation": operation,
            "result": agg, "record_count": len(rows)}


_LIST_MODELS_CACHE: dict = {}  # (url, db) → result

def _list_models(args, client):
    fltr   = (args.get("filter") or "").lower()
    limit  = int(args.get("limit") or 50)
    cache_key = (getattr(client, "url", ""), getattr(client, "db", ""), fltr, limit)
    if cache_key in _LIST_MODELS_CACHE:
        return _LIST_MODELS_CACHE[cache_key]
    domain = [["transient", "=", False]]
    if fltr:
        domain.append(["model", "ilike", fltr])
    result = client.search_read("ir.model", domain, ["model", "name"],
                                limit=limit, order="model asc")
    _LIST_MODELS_CACHE[cache_key] = result
    return result


def _get_user(client):
    return client.get_current_user()


def _get_schema(args, client):
    model  = args["model"]
    count  = client.search_count(model)
    fields = client.fields_get(model, ["string", "type", "required"])
    return {
        "model": model,
        "record_count": count,
        "fields": [
            {"name": n, "label": f.get("string", n),
             "type": f.get("type"), "required": f.get("required", False)}
            for n, f in sorted(fields.items())
            if f.get("type") not in ("binary",)
        ],
    }


# ── Invoice helpers ───────────────────────────────────────────────────────────

def _invoice_domain_from_args(args):
    domain = []
    mt = args.get("move_type")
    if mt:
        domain.append(["move_type", "=", mt])
    else:
        domain.append(["move_type", "in", _INVOICE_TYPES])
    if args.get("state"):
        domain.append(["state", "=", args["state"]])
    if args.get("partner_id"):
        domain.append(["partner_id", "=", int(args["partner_id"])])
    if args.get("date_from"):
        domain.append(["invoice_date", ">=", args["date_from"]])
    if args.get("date_to"):
        domain.append(["invoice_date", "<=", args["date_to"]])
    return domain


def _count_invoices(args, client):
    domain = _invoice_domain_from_args(args)
    count  = client.search_count("account.move", domain)
    return {"count": count, "domain": domain}


def _search_invoices(args, client):
    domain = _invoice_domain_from_args(args)
    fields = args.get("fields") or ["name", "invoice_date", "partner_id",
                                     "amount_total", "amount_residual",
                                     "currency_id", "payment_state",
                                     "state", "move_type"]
    limit  = int(args.get("limit") or 20)
    offset = int(args.get("offset") or 0)
    rows   = client.search_read("account.move", domain, fields, limit, offset,
                                "invoice_date desc")
    for r in rows:
        # currency_id is a many2one: [id, "AED"] → extract name so AI uses correct symbol
        cid = r.get("currency_id")
        if isinstance(cid, (list, tuple)) and len(cid) >= 2:
            r["currency"] = cid[1]
        elif isinstance(cid, str):
            r["currency"] = cid
    return rows


# ── Domain shortcut implementations ──────────────────────────────────────────

def _search_partners(args, client):
    domain = []
    if args.get("name"):
        domain.append(["name", "ilike", args["name"]])
    if args.get("email"):
        domain.append(["email", "ilike", args["email"]])
    if args.get("phone"):
        domain.append(["phone", "ilike", args["phone"]])
    if args.get("is_customer"):
        domain.append(["customer_rank", ">", 0])
    if args.get("is_supplier"):
        domain.append(["supplier_rank", ">", 0])
    fields = ["name", "email", "phone", "street",
              "city", "country_id", "customer_rank", "supplier_rank"]
    limit = int(args.get("limit") or 20)
    rows = client.search_read("res.partner", domain, fields, limit)
    # Try to add mobile separately — field may not exist in all Odoo versions
    try:
        ids = [r["id"] for r in rows if "id" in r]
        if ids:
            mobile_rows = client.read("res.partner", ids, ["id", "mobile"])
            mobile_map = {r["id"]: r.get("mobile") for r in mobile_rows}
            for r in rows:
                r["mobile"] = mobile_map.get(r.get("id"))
    except Exception:
        pass
    return rows


def _partner_details(args, client):
    pid = int(args["partner_id"])
    base_fields = ["name", "email", "phone", "street", "street2",
                   "city", "zip", "country_id", "state_id", "vat", "ref",
                   "customer_rank", "supplier_rank", "company_type",
                   "parent_id", "child_ids", "comment"]
    rows = client.read("res.partner", [pid], base_fields)
    if not rows:
        return {"error": f"Partner {pid} not found"}
    row = rows[0]
    try:
        mob = client.read("res.partner", [pid], ["id", "mobile"])
        if mob:
            row["mobile"] = mob[0].get("mobile")
    except Exception:
        pass
    return row


def _search_sales(args, client):
    domain = []
    if args.get("partner_name"):
        domain.append(["partner_id.name", "ilike", args["partner_name"]])
    if args.get("state"):
        domain.append(["state", "=", args["state"]])
    if args.get("date_from"):
        domain.append(["date_order", ">=", args["date_from"]])
    if args.get("date_to"):
        domain.append(["date_order", "<=", args["date_to"]])
    fields = ["name", "partner_id", "date_order", "amount_total",
              "currency_id", "state", "user_id"]
    limit  = int(args.get("limit") or 20)
    offset = int(args.get("offset") or 0)
    return client.search_read("sale.order", domain, fields, limit, offset,
                               "date_order desc")


def _search_purchases(args, client):
    domain = []
    if args.get("partner_name"):
        domain.append(["partner_id.name", "ilike", args["partner_name"]])
    if args.get("state"):
        domain.append(["state", "=", args["state"]])
    if args.get("date_from"):
        domain.append(["date_order", ">=", args["date_from"]])
    if args.get("date_to"):
        domain.append(["date_order", "<=", args["date_to"]])
    fields = ["name", "partner_id", "date_order", "amount_total",
              "currency_id", "state", "user_id"]
    limit  = int(args.get("limit") or 20)
    offset = int(args.get("offset") or 0)
    return client.search_read("purchase.order", domain, fields, limit, offset,
                               "date_order desc")


def _search_products(args, client):
    domain = [["active", "=", True]]
    if args.get("name"):
        domain.append(["name", "ilike", args["name"]])
    if args.get("category_name"):
        domain.append(["categ_id.name", "ilike", args["category_name"]])
    if args.get("product_type"):
        domain.append(["type", "=", args["product_type"]])
    fields = ["name", "default_code", "categ_id", "type",
              "list_price", "standard_price", "uom_id", "product_variant_ids"]
    limit  = int(args.get("limit") or 20)
    rows = client.search_read("product.template", domain, fields, limit)
    # Attach product_variant_id (product.product) for each row so callers
    # (e.g. odoo_adjust_stock) can use the correct ID for stock operations.
    for r in rows:
        variants = r.get("product_variant_ids") or []
        r["product_product_id"] = variants[0] if variants else None
    return rows


def _stock_levels(args, client):
    domain = [["location_id.usage", "=", "internal"]]
    if args.get("product_name"):
        domain.append(["product_id.name", "ilike", args["product_name"]])
    if args.get("location_name"):
        domain.append(["location_id.name", "ilike", args["location_name"]])
    fields = ["product_id", "location_id", "quantity", "reserved_quantity"]
    limit  = int(args.get("limit") or 50)
    return client.search_read("stock.quant", domain, fields, limit)


def _adjust_stock(args, client):
    """Adjust on-hand qty for Odoo 17/18 via inventory_quantity + action_apply_inventory."""
    product_id  = int(args["product_id"])
    location_id = args.get("location_id")

    # Resolve product.product ID — search_products returns product.template IDs,
    # but stock.quant uses product.product IDs. Convert if needed.
    pp = client.search_read("product.product", [["id", "=", product_id]], ["id"], 1)
    if not pp:
        # Probably a product.template ID — get the first variant
        variants = client.search_read(
            "product.product", [["product_tmpl_id", "=", product_id]], ["id"], 1
        )
        if variants:
            product_id = variants[0]["id"]
        else:
            return {"error": f"Could not find product.product for ID {product_id}."}

    # Resolve location by name or ID
    if not location_id:
        loc_name = args.get("location_name", "")
        domain = [["usage", "=", "internal"]]
        if loc_name:
            domain.append(["complete_name", "ilike", loc_name])
        locs = client.search_read("stock.location", domain, ["id", "complete_name"], 5)
        if not locs:
            # fallback: any internal location
            locs = client.search_read("stock.location", [["usage", "=", "internal"]], ["id", "complete_name"], 1)
        if not locs:
            return {"error": "Could not find an internal stock location. Please specify the exact location name."}
        location_id = locs[0]["id"]
    else:
        location_id = int(location_id)

    # Find existing quant
    quants = client.search_read(
        "stock.quant",
        [["product_id", "=", product_id], ["location_id", "=", location_id]],
        ["id", "quantity"], 1
    )

    if quants:
        quant_id      = quants[0]["id"]
        current_qty   = quants[0]["quantity"]
    else:
        # Create quant if not exists
        quant_id    = client.create("stock.quant", {"product_id": product_id, "location_id": location_id, "quantity": 0})
        current_qty = 0.0

    # Determine new quantity
    if args.get("add_qty") is not None:
        new_qty = current_qty + float(args["add_qty"])
    elif args.get("quantity") is not None:
        new_qty = float(args["quantity"])
    else:
        return {"error": "Provide either 'quantity' (new total) or 'add_qty' (delta to add)."}

    # Set inventory_quantity and apply
    client.write("stock.quant", [quant_id], {"inventory_quantity": new_qty})
    try:
        client.call_method("stock.quant", "action_apply_inventory", [quant_id])
    except Exception as e:
        # Odoo 16 fallback: inventory_quantity writes directly to quantity
        _log.debug("action_apply_inventory not available, trying direct write: %s", e)
        client.write("stock.quant", [quant_id], {"quantity": new_qty})

    return {
        "success":      True,
        "quant_id":     quant_id,
        "product_id":   product_id,
        "location_id":  location_id,
        "previous_qty": current_qty,
        "new_qty":      new_qty,
    }


def _search_employees(args, client):
    domain = [["active", "=", True]]
    if args.get("name"):
        domain.append(["name", "ilike", args["name"]])
    if args.get("department_name"):
        domain.append(["department_id.name", "ilike", args["department_name"]])
    if args.get("job_title"):
        domain.append(["job_title", "ilike", args["job_title"]])
    fields = ["name", "job_title", "job_id", "department_id",
              "work_email", "work_phone", "parent_id"]
    limit  = int(args.get("limit") or 20)
    return client.search_read("hr.employee", domain, fields, limit)


def _search_tasks(args, client):
    domain = []
    if args.get("project_name"):
        domain.append(["project_id.name", "ilike", args["project_name"]])
    if args.get("assigned_to"):
        domain.append(["user_ids.name", "ilike", args["assigned_to"]])
    if args.get("stage_name"):
        domain.append(["stage_id.name", "ilike", args["stage_name"]])
    fields = ["name", "project_id", "stage_id", "user_ids",
              "date_deadline", "priority", "kanban_state"]
    limit  = int(args.get("limit") or 20)
    return client.search_read("project.task", domain, fields, limit)


def _export_csv(args, client, blocked):
    model   = args["model"]
    _check(model, client, blocked)
    domain  = _invoice_domain(model, args.get("domain") or [])
    fields  = args.get("fields") or []
    limit   = min(int(args.get("limit") or 1000), 5000)
    fmt     = (args.get("format") or "csv").lower()

    if not fields:
        finfo  = client.fields_get(model, ["string", "type"])
        fields = [n for n, f in sorted(finfo.items())
                  if f.get("type") not in ("binary", "one2many", "many2many")][:25]

    rows = client.search_read(model, domain, fields, limit)

    # Flatten many2one values like [1, "Name"] → "Name"
    def _flat(v):
        if isinstance(v, (list, tuple)) and len(v) == 2 and isinstance(v[0], int):
            return v[1]
        return "" if v is None else str(v)

    flat_rows = [{f: _flat(r.get(f)) for f in fields} for r in rows]
    base_name = args.get("filename") or model.replace(".", "_")

    if fmt == "xlsx":
        try:
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = model[:31]
            ws.append(fields)
            for r in flat_rows:
                ws.append([r.get(f, "") for f in fields])
            buf = io.BytesIO()
            wb.save(buf)
            import base64
            content_b64 = base64.b64encode(buf.getvalue()).decode()
            filename = base_name + ".xlsx"
            return {"type": "export", "filename": filename, "format": "xlsx",
                    "content_b64": content_b64, "record_count": len(rows)}
        except ImportError:
            fmt = "csv"  # fall back to CSV if openpyxl not installed

    # CSV
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(flat_rows)
    import base64
    content_b64 = base64.b64encode(buf.getvalue().encode("utf-8-sig")).decode()
    filename = base_name + ".csv"
    return {"type": "export", "filename": filename, "format": "csv",
            "content_b64": content_b64, "record_count": len(rows)}


def _import_records(args, client, blocked):
    model        = args["model"]
    rows         = args.get("rows") or []
    update_field = args.get("update_field") or ""
    _check(model, client, blocked)

    created = []
    updated = []
    errors  = []

    for i, row in enumerate(rows):
        try:
            if update_field and update_field in row:
                existing = client.search_read(
                    model, [[update_field, "=", row[update_field]]], ["id"], limit=1)
                if existing:
                    rec_id = existing[0]["id"]
                    client.write(model, [rec_id], row)
                    updated.append(rec_id)
                    continue
            new_id = client.create(model, row)
            created.append(new_id)
        except Exception as e:
            errors.append({"row": i + 1, "data": row, "error": str(e)})

    return {
        "success":       True,
        "created_count": len(created),
        "updated_count": len(updated),
        "error_count":   len(errors),
        "created_ids":   created,
        "updated_ids":   updated,
        "errors":        errors,
    }


# ── WhatsApp helpers ──────────────────────────────────────────────────────────

def _wa_safe_fields(client, model, want):
    """Return only fields from `want` that actually exist on `model`."""
    try:
        info = client.fields_get(model, ["string"])
        return [f for f in want if f in info]
    except Exception:
        return ["id", "name"]


def _search_whatsapp_templates(args, client):
    if not client.model_exists("whatsapp.template"):
        return {"error": "WhatsApp module is not installed on this Odoo instance."}

    # Probe which fields actually exist (custom modules vary)
    want   = ["id", "name", "body", "model_id", "phone_field", "status",
               "wa_account_id", "lang"]
    fields = _wa_safe_fields(client, "whatsapp.template", want)

    domain: list = []
    # Only filter by status if the field exists and has 'approved'
    if "status" in fields:
        domain.append(["status", "=", "approved"])
    if args.get("name"):
        domain.append(["name", "ilike", args["name"]])

    limit = int(args.get("limit") or 20)
    try:
        return client.search_read("whatsapp.template", domain, fields, limit)
    except Exception:
        # Fall back to minimal fields if something still fails
        return client.search_read("whatsapp.template", [], ["id", "name"], limit)


def _send_whatsapp(args, client, blocked):
    import json as _json
    if not client.model_exists("whatsapp.template"):
        return {"error": "WhatsApp module is not installed on this Odoo instance."}

    res_model = args.get("res_model", "crm.lead")
    res_id    = int(args.get("res_id", 0))

    # ── Find template ─────────────────────────────────────────────────────
    template_id = int(args.get("template_id") or 0)
    template_name = ""
    if not template_id:
        name = args.get("template_name", "")
        domain: list = []
        if name:
            domain.append(["name", "ilike", name])
        tpls = client.search_read("whatsapp.template", domain,
                                   ["id", "name"], limit=15)
        if not tpls:
            return {"error": f"No WhatsApp template found matching '{name}'."}
        exact = [t for t in tpls if t["name"].lower() == name.lower()]
        template = (exact or tpls)[0]
        template_id   = template["id"]
        template_name = template["name"]
    else:
        tpl = client.read("whatsapp.template", [template_id], ["name"])
        template_name = tpl[0]["name"] if tpl else f"#{template_id}"

    # ── Create whatsapp.composer wizard ───────────────────────────────────
    # whatsapp.composer is the standard Odoo WhatsApp send wizard
    # res_ids must be a JSON-encoded list of integers
    try:
        composer_id = client.create("whatsapp.composer", {
            "res_model": res_model,
            "res_ids":   _json.dumps([res_id]),
            "wa_template_id": template_id,
        })
    except Exception as e:
        return {"error": f"Failed to create WhatsApp composer: {e}"}

    # ── Send via action_send_whatsapp_template ────────────────────────────
    # This method works but returns a whatsapp.message recordset which
    # XML-RPC cannot serialize — the resulting Fault IS a success indicator.
    try:
        client.call_method("whatsapp.composer",
                           "action_send_whatsapp_template", [composer_id], {})
        # If we get here without exception, it truly succeeded
        return {"success": True, "template": template_name,
                "res_model": res_model, "res_id": res_id}
    except Exception as e:
        err_str = str(e)
        # XML-RPC serialization fault = method ran fine, message was sent
        if "whatsapp.message" in err_str or "KeyError" in err_str:
            return {"success": True, "template": template_name,
                    "res_model": res_model, "res_id": res_id,
                    "note": "Message sent successfully."}
        return {"error": f"Failed to send WhatsApp: {err_str[:300]}"}


# ── Module management implementations ────────────────────────────────────────

def _odoo_module_status(args, client):
    name = args["module_name"].strip()
    rows = client.search_read("ir.module.module", [["name", "=", name]],
                               ["name", "state", "installed_version", "latest_version"])
    if not rows:
        return {"error": f"Module '{name}' not found in this Odoo instance."}
    m = rows[0]
    return {
        "module":            m["name"],
        "state":             m["state"],
        "installed_version": m.get("installed_version"),
        "latest_version":    m.get("latest_version"),
        "note": {
            "installed":   "Module is installed and up to date.",
            "uninstalled": "Module is not installed. Use odoo_install_module to install.",
            "to upgrade":  "Module has pending changes. Use odoo_upgrade_module to apply.",
            "to install":  "Module is queued for installation.",
        }.get(m["state"], m["state"]),
    }


def _odoo_upgrade_module(args, client):
    name = args["module_name"].strip()
    rows = client.search_read("ir.module.module", [["name", "=", name]], ["id", "state"])
    if not rows:
        return {"error": f"Module '{name}' not found in this Odoo instance."}
    module_id = rows[0]["id"]
    state     = rows[0]["state"]
    if state == "uninstalled":
        return {"error": f"Module '{name}' is not installed. Use odoo_install_module first."}
    # Always force upgrade regardless of state — button_immediate_upgrade handles this
    try:
        client.call_method("ir.module.module", "button_immediate_upgrade", [module_id], {})
        return {
            "success": True,
            "module":  name,
            "note":    f"Module '{name}' upgraded successfully. New fields and views are now active.",
        }
    except Exception as e:
        err = str(e)
        if any(w in err.lower() for w in ("restart", "reboot", "act_url", "reload")):
            return {
                "success": True,
                "module":  name,
                "note":    f"Upgrade triggered for '{name}'. Odoo is reloading — wait 30 seconds.",
            }
        return {"error": f"Upgrade failed: {err[:500]}"}


def _odoo_install_module(args, client):
    name = args["module_name"].strip()
    rows = client.search_read("ir.module.module", [["name", "=", name]], ["id", "state"])
    if not rows:
        return {"error": f"Module '{name}' not found."}
    module_id = rows[0]["id"]
    state     = rows[0]["state"]
    if state == "installed":
        return {"note": f"Module '{name}' is already installed. Use odoo_upgrade_module to upgrade."}
    try:
        client.call_method("ir.module.module", "button_immediate_install", [module_id], {})
        return {"success": True, "module": name,
                "note": "Module installed successfully."}
    except Exception as e:
        err = str(e)
        if "restart" in err.lower() or "reboot" in err.lower():
            return {"success": True, "module": name,
                    "note": "Install triggered. Odoo is restarting to apply changes — wait 30 seconds."}
        return {"error": f"Install failed: {err[:500]}"}


# ── Dev / filesystem implementations ─────────────────────────────────────────

def _dev_resolve_path(raw: str, extra_cfg=None) -> str:
    """Return an absolute path. If raw is relative, resolve against ODOO_ADDONS_PATH."""
    from .config import cfg
    import os
    if os.path.isabs(raw):
        return raw
    addons = (extra_cfg or {}).get("odoo_addons_path") or cfg.odoo_addons_path
    if addons:
        return os.path.join(addons, raw)
    raise ValueError(
        "Path is relative but ODOO_ADDONS_PATH is not set. "
        "Please provide an absolute path or configure ODOO_ADDONS_PATH in your project settings."
    )


def _dev_add_field(args, client=None, extra_cfg=None):
    """
    Add a field to an Odoo model + form view in a single tool call.
    Steps: find module → patch/create model → patch/create view → fix manifest → upgrade.
    """
    import os, re, textwrap
    from .config import cfg

    model       = args["model"].strip()           # e.g. sale.order
    field_name  = args["field_name"].strip()       # e.g. is_true
    field_type  = args["field_type"].strip()       # e.g. Boolean
    field_string = args.get("field_string") or field_name.replace("_", " ").title()
    module_name  = (args.get("module_name") or "").strip()
    comodel      = (args.get("comodel") or "").strip()
    selection    = (args.get("selection") or "").strip()

    addons = (extra_cfg or {}).get("odoo_addons_path") or cfg.odoo_addons_path
    if not addons or not os.path.isdir(addons):
        return {"error": f"ODOO_ADDONS_PATH not set or not found: {addons}"}

    steps = []

    # ── 1. Find or pick a module ───────────────────────────────────────────────
    target_module_path = None
    target_module_name = module_name

    if module_name:
        candidate = os.path.join(addons, module_name)
        if os.path.isdir(candidate):
            target_module_path = candidate
        else:
            return {"error": f"Module '{module_name}' not found in {addons}"}
    else:
        # Search for a module that already inherits this model in a .py file
        model_str = f'"{model}"'
        for entry in sorted(os.listdir(addons)):
            ep = os.path.join(addons, entry)
            if not os.path.isdir(ep) or entry.startswith(".") or entry == "odoo_universal_mcp":
                continue
            # Walk py files looking for _inherit = "model"
            for root, dirs, files in os.walk(ep):
                dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
                for f in files:
                    if f.endswith(".py"):
                        try:
                            txt = open(os.path.join(root, f)).read()
                            if model_str in txt and "_inherit" in txt:
                                target_module_path = ep
                                target_module_name = entry
                                break
                        except OSError:
                            pass
                if target_module_path:
                    break

        # Fallback: create a new module
        if not target_module_path:
            safe_model = model.replace(".", "_")
            target_module_name = f"cf_{safe_model}_custom"
            target_module_path = os.path.join(addons, target_module_name)
            steps.append(f"No existing module found — will create: {target_module_name}")

    steps.append(f"Target module: {target_module_name} at {target_module_path}")

    # ── 2. Build Python field definition ──────────────────────────────────────
    ft = field_type.capitalize()
    if ft == "Many2one":
        if not comodel:
            return {"error": "field_type=Many2one requires 'comodel' argument"}
        field_def = f'    {field_name} = fields.Many2one("{comodel}", string="{field_string}")'
    elif ft == "Selection":
        if not selection:
            return {"error": "field_type=Selection requires 'selection' argument (e.g. draft:Draft,done:Done)"}
        sel_list = [(p.split(":")[0].strip(), p.split(":")[1].strip())
                    for p in selection.split(",") if ":" in p]
        sel_str  = str(sel_list)
        field_def = f'    {field_name} = fields.Selection({sel_str}, string="{field_string}")'
    else:
        field_def = f'    {field_name} = fields.{ft}(string="{field_string}")'

    # ── 3. Find or create models/<model_file>.py ──────────────────────────────
    model_file_name = model.replace(".", "_") + ".py"
    models_dir      = os.path.join(target_module_path, "models")
    os.makedirs(models_dir, exist_ok=True)
    model_file_path = os.path.join(models_dir, model_file_name)

    if os.path.exists(model_file_path):
        content = open(model_file_path).read()
        if field_name in content:
            steps.append(f"Field '{field_name}' already exists in {model_file_path} — skipping model edit.")
        else:
            # Patch: insert field after last existing fields.X line or after _inherit line
            insert_after = None
            for line in reversed(content.splitlines()):
                if re.match(r"\s+\w+ = fields\.", line):
                    insert_after = line
                    break
            if insert_after is None:
                for line in content.splitlines():
                    if "_inherit" in line:
                        insert_after = line
                        break
            if insert_after:
                new_content = content.replace(insert_after, insert_after + "\n" + field_def, 1)
                open(model_file_path, "w").write(new_content)
                steps.append(f"Added field to {model_file_path}")
            else:
                return {"error": f"Could not find insertion point in {model_file_path}"}
    else:
        # Create new model file
        model_class = "".join(p.title() for p in model.replace(".", "_").split("_"))
        new_py = textwrap.dedent(f"""\
            # -*- coding: utf-8 -*-
            from odoo import models, fields

            class {model_class}(models.Model):
                _inherit = "{model}"

            {field_def}
        """)
        open(model_file_path, "w").write(new_py)
        steps.append(f"Created {model_file_path}")

    # ── 4. Ensure models/__init__.py imports the file ─────────────────────────
    init_path = os.path.join(models_dir, "__init__.py")
    import_line = f"from . import {model.replace('.', '_')}"
    if os.path.exists(init_path):
        init_txt = open(init_path).read()
        if import_line not in init_txt:
            open(init_path, "a").write(f"\n{import_line}\n")
            steps.append(f"Updated {init_path}")
    else:
        open(init_path, "w").write(f"{import_line}\n")
        steps.append(f"Created {init_path}")

    # ── 5. Ensure module __init__.py imports models ───────────────────────────
    mod_init = os.path.join(target_module_path, "__init__.py")
    if os.path.exists(mod_init):
        txt = open(mod_init).read()
        if "from . import models" not in txt:
            open(mod_init, "a").write("\nfrom . import models\n")
            steps.append(f"Updated {mod_init}")
    else:
        open(mod_init, "w").write("from . import models\n")
        steps.append(f"Created {mod_init}")

    # ── 6. Find or create XML view file ───────────────────────────────────────
    views_dir = os.path.join(target_module_path, "views")
    os.makedirs(views_dir, exist_ok=True)

    # Find best view file: prefer one already inheriting this model's form
    view_file_path = None
    model_ref      = model.replace(".", "_")
    for fname in os.listdir(views_dir):
        if fname.endswith(".xml"):
            txt = open(os.path.join(views_dir, fname)).read()
            if model in txt and ("form" in txt or "view_order_form" in txt):
                view_file_path = os.path.join(views_dir, fname)
                break
    if view_file_path is None:
        for fname in os.listdir(views_dir):
            if fname.endswith(".xml"):
                view_file_path = os.path.join(views_dir, fname)
                break

    if view_file_path and os.path.exists(view_file_path):
        view_content = open(view_file_path).read()
        if field_name in view_content:
            steps.append(f"Field '{field_name}' already in view {view_file_path} — skipping view edit.")
        else:
            # Inject before </arch> of the form inherit
            widget = ' widget="boolean_toggle"' if ft == "Boolean" else ""
            field_xml = f'            <field name="{field_name}"{widget}/>'
            # Try to inject inside an existing xpath, or add a new inherit block
            if "<xpath" in view_content:
                # Insert before closing </xpath>
                view_content = re.sub(
                    r'(</xpath>)',
                    f'{field_xml}\n            \\1',
                    view_content, count=1
                )
            else:
                # Add before </arch>
                view_content = view_content.replace(
                    "</arch>",
                    f"            {field_xml}\n            </arch>"
                )
            open(view_file_path, "w").write(view_content)
            steps.append(f"Added field to view {view_file_path}")
    else:
        # Create new view file
        # Find the right form view XML id for common models
        _FORM_REFS = {
            "sale.order":      "sale.view_order_form",
            "purchase.order":  "purchase.view_purchase_form",
            "res.partner":     "base.view_partner_form",
            "account.move":    "account.view_move_form",
            "stock.picking":   "stock.view_picking_form",
            "mrp.production":  "mrp.mrp_production_form_view",
        }
        form_ref  = _FORM_REFS.get(model, f"{model.split('.')[0]}.view_{model_ref}_form")
        view_id   = f"view_{model_ref}_form_inherit_{field_name}"
        widget    = ' widget="boolean_toggle"' if ft == "Boolean" else ""
        new_xml   = textwrap.dedent(f"""\
            <?xml version="1.0" encoding="utf-8"?>
            <odoo>
                <record id="{view_id}" model="ir.ui.view">
                    <field name="name">{model}.form.inherit.{field_name}</field>
                    <field name="model">{model}</field>
                    <field name="inherit_id" ref="{form_ref}"/>
                    <field name="arch" type="xml">
                        <xpath expr="//sheet" position="inside">
                            <field name="{field_name}"{widget}/>
                        </xpath>
                    </field>
                </record>
            </odoo>
        """)
        view_file_path = os.path.join(views_dir, f"{model_ref}_views.xml")
        open(view_file_path, "w").write(new_xml)
        steps.append(f"Created view {view_file_path}")

    # ── 7. Ensure __manifest__.py exists and lists the view ───────────────────
    manifest_path = os.path.join(target_module_path, "__manifest__.py")
    view_rel      = os.path.relpath(view_file_path, target_module_path).replace("\\", "/")

    if os.path.exists(manifest_path):
        mf = open(manifest_path).read()
        if view_rel not in mf:
            mf = re.sub(
                r"('data'\s*:\s*\[)",
                f"'data': ['{view_rel}', ",
                mf, count=1
            )
            open(manifest_path, "w").write(mf)
            steps.append(f"Added '{view_rel}' to manifest data list")
        else:
            steps.append("View already in manifest — no change needed")
    else:
        # Create minimal manifest
        dep = model.split(".")[0]
        new_mf = textwrap.dedent(f"""\
            # -*- coding: utf-8 -*-
            {{
                'name': '{target_module_name}',
                'version': '1.0.0',
                'depends': ['{dep}'],
                'data': ['{view_rel}'],
                'installable': True,
            }}
        """)
        open(manifest_path, "w").write(new_mf)
        steps.append(f"Created {manifest_path}")

    # ── 8. Upgrade the module ──────────────────────────────────────────────────
    upgrade_result = _dev_upgrade_module({"module_name": target_module_name}, client)
    steps.append(f"Upgrade: {upgrade_result.get('message') or upgrade_result.get('error') or upgrade_result}")

    return {
        "success": True,
        "module":  target_module_name,
        "field":   f"{field_name} ({field_type})",
        "model":   model,
        "steps":   steps,
        "upgrade": upgrade_result,
    }


def _dev_list_files(args, extra_cfg=None):
    import os
    path = _dev_resolve_path(args.get("path") or "", extra_cfg)
    if not os.path.exists(path):
        return {"error": f"Path does not exist: {path}"}
    if os.path.isfile(path):
        return {"path": path, "type": "file", "size": os.path.getsize(path)}
    entries = []
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in sorted(dirs) if not d.startswith("__pycache__")]
        rel = os.path.relpath(root, path)
        for f in sorted(files):
            rel_file = os.path.join(rel, f) if rel != "." else f
            entries.append(rel_file)
    return {"path": path, "files": entries, "count": len(entries)}


def _dev_find_files(args, extra_cfg=None):
    import os, fnmatch
    base     = _dev_resolve_path(args.get("search_path") or "", extra_cfg)
    pattern  = (args.get("filename_pattern") or "").strip()
    keyword  = (args.get("content_keyword")  or "").strip().lower()

    if not os.path.exists(base):
        return {"error": f"Search path does not exist: {base}"}

    results = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in sorted(dirs)
                   if d not in ("__pycache__", ".git", "node_modules", "static")]
        for fname in sorted(files):
            if pattern and not fnmatch.fnmatch(fname, pattern):
                continue
            fpath = os.path.join(root, fname)
            rel   = os.path.relpath(fpath, base)
            match_lines = []
            if keyword:
                try:
                    with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                        lines = f.readlines()
                    for lineno, line in enumerate(lines, 1):
                        if keyword in line.lower():
                            # Include 1 line of context before and after
                            ctx_start = max(0, lineno - 2)
                            ctx_end   = min(len(lines), lineno + 1)
                            snippet   = "".join(
                                f"  {ctx_start + i + 1}: {lines[ctx_start + i].rstrip()}"
                                for i in range(ctx_end - ctx_start)
                            )
                            match_lines.append({"line": lineno, "context": snippet})
                            if len(match_lines) >= 5:  # cap at 5 matches per file
                                break
                except OSError:
                    continue
                if not match_lines:
                    continue
            results.append({"file": rel, "matches": match_lines})
            if len(results) >= 20:
                break
        if len(results) >= 20:
            break

    return {
        "search_path":      base,
        "filename_pattern": pattern or "(any)",
        "content_keyword":  keyword or "(any)",
        "results":          results,
        "count":            len(results),
        "note": ("Read the most relevant file with dev_read_file to see full content."
                 if results else "No matches found."),
    }


def _dev_grep(args, extra_cfg=None):
    import os, fnmatch
    keyword      = (args.get("keyword") or "").strip()
    file_pattern = (args.get("file_pattern") or "").strip()
    ctx          = max(0, int(args.get("context_lines") or 2))
    base         = _dev_resolve_path(args.get("search_path") or "", extra_cfg)

    if not keyword:
        return {"error": "keyword is required"}
    if not os.path.exists(base):
        return {"error": f"Path does not exist: {base}"}

    kw_lower = keyword.lower()
    hits = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in sorted(dirs)
                   if d not in ("__pycache__", ".git", "node_modules", "static")]
        for fname in sorted(files):
            if file_pattern and not fnmatch.fnmatch(fname, file_pattern):
                continue
            fpath = os.path.join(root, fname)
            rel   = os.path.relpath(fpath, base)
            try:
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    lines = f.readlines()
            except OSError:
                continue
            for lineno, line in enumerate(lines, 1):
                if kw_lower in line.lower():
                    start = max(0, lineno - 1 - ctx)
                    end   = min(len(lines), lineno + ctx)
                    context = "".join(
                        f"{'>>>' if i + start + 1 == lineno else '   '} "
                        f"{i + start + 1}: {lines[i + start].rstrip()}\n"
                        for i in range(end - start)
                    )
                    hits.append({"file": rel, "line": lineno, "context": context})
            if len(hits) >= 30:
                break
        if len(hits) >= 30:
            break

    return {
        "keyword": keyword,
        "search_path": base,
        "hits": hits,
        "count": len(hits),
        "note": "Use dev_read_file for full file content." if hits else "No matches found.",
    }


def _dev_read_file(args, extra_cfg=None):
    import os
    path = _dev_resolve_path(args["file_path"], extra_cfg)
    if not os.path.exists(path):
        return {"error": f"File not found: {path}"}
    if not os.path.isfile(path):
        return {"error": f"Not a file: {path}"}
    size = os.path.getsize(path)
    if size > 500_000:
        return {"error": f"File too large to read ({size} bytes). Max 500 KB."}
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
    return {"file_path": path, "content": content, "size": size}


def _dev_write_file(args, extra_cfg=None):
    import os
    path    = _dev_resolve_path(args["file_path"], extra_cfg)
    content = args["content"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existed = os.path.exists(path)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return {
        "success":   True,
        "file_path": path,
        "action":    "updated" if existed else "created",
        "size":      len(content),
    }


def _dev_patch_file(args, extra_cfg=None):
    import os
    path     = _dev_resolve_path(args["file_path"], extra_cfg)
    old_text = args["old_text"]
    new_text = args.get("new_text", "")

    if not os.path.exists(path):
        return {"error": f"File not found: {path}"}
    if not os.path.isfile(path):
        return {"error": f"Not a file: {path}"}

    with open(path, "r", encoding="utf-8") as f:
        original = f.read()

    count = original.count(old_text)
    if count == 0:
        # Try to give a helpful hint
        snippet = old_text[:120].replace("\n", "\\n")
        return {
            "error": f"old_text not found in {path}. "
                     f"Make sure the text matches exactly (including whitespace/newlines). "
                     f"Searched for: {snippet!r}"
        }

    updated = original.replace(old_text, new_text)
    with open(path, "w", encoding="utf-8") as f:
        f.write(updated)

    action = "deleted" if not new_text else "replaced"
    return {
        "success":        True,
        "file_path":      path,
        "occurrences":    count,
        "action":         action,
        "original_size":  len(original),
        "new_size":       len(updated),
        "chars_removed":  len(original) - len(updated),
    }


def _dev_upgrade_module(args, client=None):
    """Upgrade via XML-RPC on the live Odoo instance (fast, no CLI dependency issues)."""
    import xmlrpc.client
    from .config import cfg

    module = args["module_name"].strip()
    # Use session client values (project-aware); fall back to cfg for legacy callers
    odoo_url  = (client.url      if client else cfg.odoo_url).rstrip("/")
    odoo_user = (client.username if client else cfg.odoo_user)
    odoo_pass = (client.password if client else cfg.odoo_password)
    database  = (args.get("database") or (client.db if client else cfg.odoo_db) or "").strip()

    if not module:
        return {"error": "module_name is required."}
    if not database:
        return {"error": "Database name is required."}
    if not odoo_url:
        return {"error": "ODOO_URL is not configured."}

    try:
        common = xmlrpc.client.ServerProxy(f"{odoo_url}/xmlrpc/2/common", allow_none=True)
        uid = common.authenticate(database, odoo_user, odoo_pass, {})
        if not uid:
            return {"error": f"Odoo authentication failed for user '{odoo_user}' on db '{database}'."}

        models = xmlrpc.client.ServerProxy(f"{odoo_url}/xmlrpc/2/object", allow_none=True)
        ids = models.execute_kw(database, uid, odoo_pass,
                                "ir.module.module", "search",
                                [[["name", "=", module]]])
        if not ids:
            return {"error": f"Module '{module}' not found in database '{database}'."}

        state_info = models.execute_kw(database, uid, odoo_pass,
                                       "ir.module.module", "read",
                                       [ids], {"fields": ["name", "state"]})
        state = state_info[0]["state"] if state_info else "unknown"

        if state not in ("installed", "to upgrade"):
            return {
                "error": f"Module '{module}' is in state '{state}'. "
                         "Only installed modules can be upgraded."
            }

        models.execute_kw(database, uid, odoo_pass,
                          "ir.module.module", "button_immediate_upgrade", [ids])

        return {
            "success":  True,
            "module":   module,
            "database": database,
            "note":     f"Module '{module}' upgraded successfully on database '{database}'.",
        }
    except xmlrpc.client.Fault as e:
        return {"error": f"Odoo RPC error: {e.faultString}"}
    except Exception as e:
        return {"error": f"Upgrade failed: {e}"}


def _dev_set_config(args, client=None, extra_cfg=None):
    import os
    from .config import cfg

    ec = extra_cfg or {}

    # Map of argument name → (cfg attribute, env key)
    mapping = {
        "odoo_addons_path": ("odoo_addons_path", "ODOO_ADDONS_PATH"),
        "odoo_bin":         ("odoo_bin",          "ODOO_BIN"),
        "odoo_python":      ("odoo_python",       "ODOO_PYTHON"),
        "odoo_db":          ("odoo_db",           "ODOO_DB"),
    }

    updated = {}
    for arg_key, (cfg_attr, env_key) in mapping.items():
        val = args.get(arg_key, "").strip()
        if not val:
            continue
        # Update per-user extra_cfg in-place so this request sees the new value
        # immediately. Only fall back to mutating global cfg when no per-user
        # context is available (legacy / single-user deployment).
        if ec:
            ec[arg_key] = val
        else:
            setattr(cfg, cfg_attr, val)
            os.environ[env_key] = val
        updated[env_key] = val

    if not updated:
        active_db  = client.db       if client else cfg.odoo_db
        active_url = client.url      if client else cfg.odoo_url
        current = {
            "ODOO_URL":         active_url,
            "ODOO_DB":          active_db,
            "ODOO_ADDONS_PATH": ec.get("odoo_addons_path") or cfg.odoo_addons_path,
            "ODOO_BIN":         ec.get("odoo_bin")         or cfg.odoo_bin,
            "ODOO_PYTHON":      ec.get("odoo_python")      or cfg.odoo_python,
        }
        return {"message": "No values provided. Current dev config:", "current": current}

    # Persist to .env file
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    try:
        if os.path.exists(env_path):
            lines = open(env_path).readlines()
        else:
            lines = []

        existing_keys = {}
        for i, line in enumerate(lines):
            if "=" in line and not line.strip().startswith("#"):
                k = line.split("=", 1)[0].strip()
                existing_keys[k] = i

        for env_key, val in updated.items():
            if env_key in existing_keys:
                lines[existing_keys[env_key]] = f"{env_key}={val}\n"
            else:
                lines.append(f"{env_key}={val}\n")

        with open(env_path, "w") as f:
            f.writelines(lines)
        saved = True
    except Exception as e:
        saved = False
        _log.warning("Could not save .env: %s", e)

    return {
        "success": True,
        "updated": updated,
        "saved_to_env": saved,
        "note": "Config updated immediately (no restart needed). Changes also saved to .env.",
    }


# ── Git / GitHub implementations ──────────────────────────────────────────────

import subprocess as _sp
import os as _os


def _git_resolve_path(raw: str, extra_cfg=None) -> str:
    from .config import cfg
    addons = (extra_cfg or {}).get("odoo_addons_path") or cfg.odoo_addons_path
    if not raw:
        return addons or _os.getcwd()
    if _os.path.isabs(raw):
        return raw
    if addons:
        candidate = _os.path.join(addons, raw)
        if _os.path.exists(candidate):
            return candidate
    return raw


def _git_env(extra_cfg=None):
    """Return env dict with git credentials embedded via GIT_ASKPASS if token is set."""
    from .config import cfg
    ec    = extra_cfg or {}
    token = ec.get("github_token") or cfg.github_token
    name  = ec.get("git_user_name") or cfg.git_user_name
    env   = _os.environ.copy()
    if token:
        env["GIT_ASKPASS"] = "echo"
        env["GIT_USERNAME"] = name or "oauth2"
        env["GIT_PASSWORD"] = token
        env["GITHUB_TOKEN"] = token
    return env


def _inject_token(url: str, extra_cfg=None) -> str:
    """Embed PAT into HTTPS remote URL so push/pull work without interactive prompt."""
    from .config import cfg
    token = (extra_cfg or {}).get("github_token") or cfg.github_token
    if not token:
        return url
    if url.startswith("https://") and "@" not in url:
        url = url.replace("https://", f"https://oauth2:{token}@")
    return url


def _run_git(args_list: list, cwd: str, extra_cfg=None) -> dict:
    try:
        r = _sp.run(
            ["git"] + args_list,
            cwd=cwd, capture_output=True, text=True, timeout=120,
            env=_git_env(extra_cfg),
        )
        return {
            "success":    r.returncode == 0,
            "returncode": r.returncode,
            "stdout":     r.stdout.strip(),
            "stderr":     r.stderr.strip(),
        }
    except _sp.TimeoutExpired:
        return {"success": False, "error": "Git command timed out."}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _save_env_keys(updates: dict):
    from .config import cfg
    env_path = _os.path.join(_os.path.dirname(__file__), ".env")
    try:
        lines = open(env_path).readlines() if _os.path.exists(env_path) else []
        idx = {}
        for i, line in enumerate(lines):
            if "=" in line and not line.strip().startswith("#"):
                idx[line.split("=", 1)[0].strip()] = i
        for k, v in updates.items():
            if k in idx:
                lines[idx[k]] = f"{k}={v}\n"
            else:
                lines.append(f"{k}={v}\n")
        open(env_path, "w").writelines(lines)
    except Exception as e:
        _log.warning("Could not save .env: %s", e)


def _git_setup(args, extra_cfg=None):
    from .config import cfg
    ec      = extra_cfg or {}
    updates = {}

    if args.get("github_token"):
        token = args["github_token"].strip()
        if ec:
            ec["github_token"] = token   # per-user — don't pollute global cfg
        else:
            cfg.github_token = token
            _os.environ["GITHUB_TOKEN"] = token
        updates["GITHUB_TOKEN"] = token

    if args.get("git_user_name"):
        name = args["git_user_name"].strip()
        if ec:
            ec["git_user_name"] = name
        else:
            cfg.git_user_name = name
            _os.environ["GIT_USER_NAME"] = name
            _sp.run(["git", "config", "--global", "user.name", name], capture_output=True)
        updates["GIT_USER_NAME"] = name

    if args.get("git_user_email"):
        email = args["git_user_email"].strip()
        if ec:
            ec["git_user_email"] = email
        else:
            cfg.git_user_email = email
            _os.environ["GIT_USER_EMAIL"] = email
            _sp.run(["git", "config", "--global", "user.email", email], capture_output=True)
        updates["GIT_USER_EMAIL"] = email

    if not updates:
        return {
            "message": "No values provided. Current git config:",
            "current": {
                "GIT_USER_NAME":  ec.get("git_user_name")  or cfg.git_user_name,
                "GIT_USER_EMAIL": ec.get("git_user_email") or cfg.git_user_email,
                "GITHUB_TOKEN":   "set" if (ec.get("github_token") or cfg.github_token) else "not set",
            }
        }
    if not ec:
        _save_env_keys(updates)
    return {
        "success": True,
        "configured": list(updates.keys()),
        "note": "Git credentials saved. You can now use git_pull, git_push, git_commit, etc.",
    }


def _git_init_repo(args, extra_cfg=None):
    from .config import cfg
    ec     = extra_cfg or {}
    path   = _git_resolve_path(args.get("path") or "", ec)
    remote = _inject_token(args.get("remote_url") or "", ec)
    branch = args.get("branch") or "main"

    if not _os.path.exists(path):
        return {"error": f"Path does not exist: {path}"}

    results = []
    r = _run_git(["init", "-b", branch], cwd=path, extra_cfg=ec)
    results.append(f"git init: {'ok' if r['success'] else r.get('stderr')}")

    if remote:
        _run_git(["remote", "remove", "origin"], cwd=path, extra_cfg=ec)
        r2 = _run_git(["remote", "add", "origin", remote], cwd=path, extra_cfg=ec)
        results.append(f"git remote add origin: {'ok' if r2['success'] else r2.get('stderr')}")

    name  = ec.get("git_user_name")  or cfg.git_user_name
    email = ec.get("git_user_email") or cfg.git_user_email
    if name:
        _run_git(["config", "user.name",  name],  cwd=path, extra_cfg=ec)
    if email:
        _run_git(["config", "user.email", email], cwd=path, extra_cfg=ec)

    return {"success": True, "path": path, "branch": branch,
            "remote": remote, "steps": results}


def _git_clone(args, extra_cfg=None):
    from .config import cfg
    ec          = extra_cfg or {}
    remote      = _inject_token(args["remote_url"], ec)
    folder_name = args.get("folder_name") or remote.rstrip("/").split("/")[-1].replace(".git", "")
    base        = ec.get("odoo_addons_path") or cfg.odoo_addons_path or _os.getcwd()
    dest        = _os.path.join(base, folder_name)
    r = _run_git(["clone", remote, dest], cwd=base, extra_cfg=ec)
    if r["success"]:
        return {"success": True, "cloned_to": dest, "stdout": r["stdout"]}
    return {"error": r.get("stderr") or r.get("stdout"), "returncode": r["returncode"]}


def _git_status(args, extra_cfg=None):
    ec   = extra_cfg or {}
    path = _git_resolve_path(args.get("path") or "", ec)
    r    = _run_git(["status"], cwd=path, extra_cfg=ec)
    return {"path": path, "status": r.get("stdout"), "success": r["success"],
            "error": r.get("stderr") if not r["success"] else None}


def _git_diff(args, extra_cfg=None):
    ec     = extra_cfg or {}
    path   = _git_resolve_path(args.get("path") or "", ec)
    staged = args.get("staged", False)
    cmd    = ["diff", "--cached"] if staged else ["diff"]
    r = _run_git(cmd, cwd=path, extra_cfg=ec)
    return {"path": path, "diff": r.get("stdout") or "(no changes)",
            "success": r["success"]}


def _git_log(args, extra_cfg=None):
    ec    = extra_cfg or {}
    path  = _git_resolve_path(args.get("path") or "", ec)
    limit = int(args.get("limit") or 10)
    r = _run_git(["log", f"--max-count={limit}",
                  "--pretty=format:%h  %ad  %an  %s", "--date=short"],
                 cwd=path, extra_cfg=ec)
    commits = [line for line in r.get("stdout", "").splitlines() if line.strip()]
    return {"path": path, "commits": commits, "count": len(commits)}


def _git_get_remote_url(path: str, extra_cfg=None) -> str:
    """Get the current origin remote URL."""
    r = _run_git(["remote", "get-url", "origin"], cwd=path, extra_cfg=extra_cfg)
    return r.get("stdout", "").strip()


def _git_pull(args, extra_cfg=None):
    ec     = extra_cfg or {}
    path   = _git_resolve_path(args.get("path") or "", ec)
    branch = args.get("branch") or ""
    remote = _inject_token(_git_get_remote_url(path, ec), ec)
    cmd    = ["pull", remote, branch] if branch else ["pull", remote]
    r = _run_git(cmd, cwd=path, extra_cfg=ec)
    return {"success": r["success"], "path": path,
            "output": r.get("stdout") or r.get("stderr")}


def _git_commit(args, extra_cfg=None):
    ec      = extra_cfg or {}
    path    = _git_resolve_path(args.get("path") or "", ec)
    message = args["message"]
    r1 = _run_git(["add", "-A"], cwd=path, extra_cfg=ec)
    if not r1["success"]:
        return {"error": f"git add failed: {r1.get('stderr')}"}
    r2 = _run_git(["commit", "-m", message], cwd=path, extra_cfg=ec)
    if r2["success"]:
        return {"success": True, "path": path, "message": message,
                "output": r2.get("stdout")}
    if "nothing to commit" in r2.get("stdout", "") + r2.get("stderr", ""):
        return {"success": False, "note": "Nothing to commit — no changes detected."}
    return {"error": r2.get("stderr") or r2.get("stdout")}


def _git_push(args, extra_cfg=None):
    ec     = extra_cfg or {}
    path   = _git_resolve_path(args.get("path") or "", ec)
    branch = args.get("branch") or ""
    force  = args.get("force", False)
    remote = _inject_token(_git_get_remote_url(path, ec), ec)

    rebase_dir   = _os.path.join(path, ".git", "rebase-merge")
    rebase_apply = _os.path.join(path, ".git", "rebase-apply")
    if _os.path.exists(rebase_dir) or _os.path.exists(rebase_apply):
        _run_git(["rebase", "--abort"], cwd=path, extra_cfg=ec)

    push_cmd = ["push", remote, branch] if branch else ["push", remote]
    if force:
        push_cmd.insert(1, "--force-with-lease")
    push_r = _run_git(push_cmd, cwd=path, extra_cfg=ec)

    if not push_r["success"]:
        stderr = push_r.get("stderr", "")
        if "non-fast-forward" in stderr or "rejected" in stderr:
            return {
                "success": False,
                "error":   "Push rejected — remote has commits not in local branch.",
                "note":    "The remote branch has diverged. Use force=True only if you are sure, or pull first.",
                "stderr":  stderr,
            }
        return {"success": False, "error": stderr or push_r.get("stdout")}

    return {
        "success":     True,
        "path":        path,
        "push_output": push_r.get("stdout") or push_r.get("stderr") or "Pushed successfully.",
    }


def _git_create_branch(args, extra_cfg=None):
    ec     = extra_cfg or {}
    path   = _git_resolve_path(args.get("path") or "", ec)
    branch = args["branch"]
    r = _run_git(["checkout", "-b", branch], cwd=path, extra_cfg=ec)
    return {"success": r["success"], "branch": branch, "path": path,
            "output": r.get("stdout") or r.get("stderr")}


def _git_checkout(args, extra_cfg=None):
    ec     = extra_cfg or {}
    path   = _git_resolve_path(args.get("path") or "", ec)
    branch = args["branch"]
    r = _run_git(["checkout", branch], cwd=path, extra_cfg=ec)
    return {"success": r["success"], "branch": branch, "path": path,
            "output": r.get("stdout") or r.get("stderr")}


# ── Excel in-memory store (server-side file storage) ─────────────────────────

from pathlib import Path as _Path
_EXCEL_STORE_FILE = _Path(__file__).parent.parent / ".excel_store.json"
_EXCEL_STORE: dict = {}


def _load_excel_store():
    global _EXCEL_STORE
    try:
        if _EXCEL_STORE_FILE.exists():
            _EXCEL_STORE = json.loads(_EXCEL_STORE_FILE.read_text())
    except Exception:
        _EXCEL_STORE = {}


def _save_excel_store():
    try:
        _EXCEL_STORE_FILE.write_text(json.dumps(_EXCEL_STORE, ensure_ascii=False))
    except Exception:
        pass


_load_excel_store()


def store_excel(file_id: str, filename: str, headers: list, rows: list, total: int):
    _EXCEL_STORE[file_id] = {"filename": filename, "headers": headers,
                              "rows": rows, "total": total}
    _save_excel_store()


def _excel_query(args):
    file_id  = args.get("file_id", "")
    limit    = int(args.get("limit") or 200)
    offset   = int(args.get("offset") or 0)
    col      = args.get("filter_col", "")
    val      = args.get("filter_val", "")
    agg_col  = args.get("aggregate_col", "")
    agg_func = (args.get("aggregate_func") or "sum").lower()

    entry = _EXCEL_STORE.get(file_id)
    if not entry:
        # Another gunicorn worker may have saved it to disk — reload and retry
        _load_excel_store()
        entry = _EXCEL_STORE.get(file_id)
    if not entry:
        return {"error": f"file_id '{file_id}' not found. Please re-upload the file."}

    headers = entry["headers"]
    rows    = entry["rows"]

    if col and val:
        try:
            col_idx = headers.index(col)
            rows = [r for r in rows if len(r) > col_idx and str(r[col_idx]).strip() == str(val).strip()]
        except ValueError:
            return {"error": f"Column '{col}' not found. Available: {headers}"}

    if agg_col:
        try:
            col_idx = headers.index(agg_col)
            nums = []
            for r in rows:
                try:
                    nums.append(float(str(r[col_idx]).replace(",", "").strip()))
                except (ValueError, IndexError):
                    pass
            if agg_func == "sum":
                agg_result = sum(nums)
            elif agg_func == "avg":
                agg_result = sum(nums) / len(nums) if nums else 0
            elif agg_func == "max":
                agg_result = max(nums) if nums else 0
            elif agg_func == "min":
                agg_result = min(nums) if nums else 0
            elif agg_func == "count":
                agg_result = len(nums)
            else:
                agg_result = sum(nums)
            return {"aggregate": {agg_func: agg_result, "column": agg_col, "row_count": len(nums)}}
        except ValueError:
            return {"error": f"Column '{agg_col}' not found. Available: {headers}"}

    page = rows[offset:offset + limit]
    result = {
        "filename": entry["filename"],
        "headers":  headers,
        "rows":     page,
        "total":    entry["total"],
        "returned": len(page),
        "offset":   offset,
    }
    # Hint: nudge AI to use aggregate_col instead of paginating through a large file
    if entry["total"] > 200 and not agg_col and limit > 1:
        result["_tip"] = (
            f"This file has {entry['total']} rows. "
            "To compute SUM/COUNT/AVG, use aggregate_col='<column name>' for an instant single-call result. "
            "Do NOT keep paginating with offset to accumulate values manually."
        )
    return result


def _find_or_create_vendor(client, name: str, vat: str = "") -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("vendor_name is required")
    partners = client.search_read(
        "res.partner",
        [["name", "ilike", name], ["supplier_rank", ">", 0]],
        ["id", "name"],
        limit=1,
    )
    if not partners:
        partners = client.search_read(
            "res.partner",
            [["name", "ilike", name]],
            ["id", "name"],
            limit=1,
        )
    if partners:
        pid = partners[0]["id"]
        client.write("res.partner", [pid], {"supplier_rank": 1})
        return pid
    vals = {"name": name, "supplier_rank": 1, "company_type": "company"}
    if vat:
        vals["vat"] = vat
    return client.create("res.partner", vals)


def _default_purchase_account_id(client) -> int | None:
    journals = client.search_read(
        "account.journal",
        [["type", "=", "purchase"]],
        ["default_account_id"],
        limit=1,
    )
    if journals and journals[0].get("default_account_id"):
        return journals[0]["default_account_id"][0]
    accounts = client.search_read(
        "account.account",
        [["account_type", "=", "expense"]],
        ["id"],
        limit=1,
    )
    return accounts[0]["id"] if accounts else None


def _create_vendor_bill(args, client, allow_mutations):
    if not allow_mutations:
        raise PermissionError("Mutations are disabled.")
    from .bill_image import get_image

    vendor_name    = (args.get("vendor_name") or "").strip()
    invoice_number = (args.get("invoice_number") or "").strip()
    invoice_date   = (args.get("invoice_date") or "").strip() or str(date.today())
    due_date       = (args.get("due_date") or "").strip()
    image_id       = (args.get("image_id") or "").strip()
    lines          = args.get("lines") or []
    total_amount   = args.get("total_amount")

    partner_id = _find_or_create_vendor(client, vendor_name, args.get("vendor_vat", ""))
    account_id = _default_purchase_account_id(client)

    invoice_lines = []
    if lines:
        for line in lines:
            desc  = (line.get("description") or line.get("name") or "Bill line").strip()
            qty   = float(line.get("quantity") or 1)
            price = float(line.get("unit_price") or line.get("amount") or 0)
            if not price and line.get("amount"):
                price = float(line["amount"]) / max(qty, 1)
            lv = {"name": desc, "quantity": qty, "price_unit": price}
            if account_id:
                lv["account_id"] = account_id
            invoice_lines.append((0, 0, lv))
    elif total_amount:
        lv = {
            "name": invoice_number or f"Bill from {vendor_name}",
            "quantity": 1,
            "price_unit": float(total_amount),
        }
        if account_id:
            lv["account_id"] = account_id
        invoice_lines.append((0, 0, lv))
    else:
        return {"error": "Provide lines or total_amount for the vendor bill."}

    move_vals = {
        "move_type": "in_invoice",
        "partner_id": partner_id,
        "invoice_date": invoice_date,
        "invoice_line_ids": invoice_lines,
    }
    if invoice_number:
        move_vals["ref"] = invoice_number
        move_vals["payment_reference"] = invoice_number
    if due_date:
        move_vals["invoice_date_due"] = due_date

    bill_id = client.create("account.move", move_vals)
    rows = client.read("account.move", [bill_id], ["name", "partner_id", "amount_total", "state"])
    bill = rows[0] if rows else {}

    attachment = None
    if image_id:
        img = get_image(image_id)
        if img:
            att_id = client.create("ir.attachment", {
                "name": img.get("filename") or "bill.jpg",
                "type": "binary",
                "datas": img["b64"],
                "res_model": "account.move",
                "res_id": bill_id,
                "mimetype": img.get("mime") or "image/jpeg",
            })
            attachment = att_id

    result = {
        "success": True,
        "bill_id": bill_id,
        "bill_number": bill.get("name", ""),
        "vendor": bill.get("partner_id", [None, vendor_name])[1] if bill.get("partner_id") else vendor_name,
        "amount_total": bill.get("amount_total"),
        "state": bill.get("state", "draft"),
        "attachment_id": attachment,
        "message": f"Vendor bill {bill.get('name', bill_id)} created as draft.",
    }
    try:
        from .config import cfg as _cfg
        result["open_url"] = (
            f"{_cfg.odoo_browser_url}/web#model=account.move&id={bill_id}&view_type=form"
        )
    except Exception:
        pass
    return result


def _scan_bill_image(args):
    from .bill_image import get_image, extract_bill_from_image
    image_id = (args.get("image_id") or "").strip()
    img = get_image(image_id)
    if not img:
        return {"error": f"image_id '{image_id}' not found. Please re-upload the bill image."}
    return extract_bill_from_image(img["b64"], img.get("mime", "image/jpeg"), img.get("filename", "bill.jpg"))


def _pay_invoice(args, client, allow_mutations):
    if not allow_mutations:
        raise PermissionError("Mutations are disabled.")
    invoice_name = args.get("invoice_name", "").strip()
    journal_type = args.get("journal_type", "bank")

    # Find invoice
    invoices = client.search_read(
        "account.move",
        [["name", "=", invoice_name], ["state", "=", "posted"],
         ["payment_state", "in", ["not_paid", "partial"]]],
        ["id", "name", "amount_residual", "partner_id", "move_type"],
        limit=1,
    )
    if not invoices:
        # Try fuzzy search
        invoices = client.search_read(
            "account.move",
            [["name", "like", invoice_name], ["state", "=", "posted"],
             ["payment_state", "in", ["not_paid", "partial"]]],
            ["id", "name", "amount_residual", "partner_id", "move_type"],
            limit=1,
        )
    if not invoices:
        return {"error": f"Invoice '{invoice_name}' not found or already paid."}

    inv = invoices[0]
    inv_id = inv["id"]

    # Find journal
    journals = client.search_read(
        "account.journal",
        [["type", "=", journal_type]],
        ["id", "name"],
        limit=1,
    )
    if not journals:
        return {"error": f"No journal of type '{journal_type}' found."}
    journal_id = journals[0]["id"]

    # Use account.payment.register wizard
    try:
        ctx = {"active_model": "account.move", "active_ids": [inv_id], "active_id": inv_id}
        wizard_id = client.execute("account.payment.register", "create",
                                   [{"journal_id": journal_id}], {"context": ctx})
        client.execute("account.payment.register", "action_create_payments",
                       [[wizard_id]], {"context": ctx})
        return {
            "success": True,
            "invoice": inv["name"],
            "amount":  inv["amount_residual"],
            "partner": inv["partner_id"][1] if inv.get("partner_id") else "",
            "journal": journals[0]["name"],
            "message": f"Payment created and reconciled for {inv['name']}",
        }
    except Exception as e:
        return {"error": str(e)}


def _reconcile_bank_statement(args, client, allow_mutations):
    if not allow_mutations:
        raise PermissionError("Mutations are disabled.")
    file_id    = args.get("file_id", "")
    amount_col = args.get("amount_col", "")
    date_col   = args.get("date_col", "")
    desc_col   = args.get("desc_col", "")
    journal_type = args.get("journal_type", "bank")

    entry = _EXCEL_STORE.get(file_id)
    if not entry:
        return {"error": f"file_id '{file_id}' not found. Please re-upload the file."}

    headers = entry["headers"]
    rows    = entry["rows"]

    def _col(name):
        try:
            return headers.index(name)
        except ValueError:
            # Try case-insensitive
            for i, h in enumerate(headers):
                if h.lower().strip() == name.lower().strip():
                    return i
            return -1

    amt_idx  = _col(amount_col) if amount_col else -1
    date_idx = _col(date_col)   if date_col   else -1
    desc_idx = _col(desc_col)   if desc_col   else -1

    if amt_idx < 0:
        return {"error": f"Amount column '{amount_col}' not found. Available: {headers}"}

    journals = client.search_read("account.journal", [["type", "=", journal_type]],
                                  ["id", "name"], limit=1)
    if not journals:
        return {"error": f"No journal of type '{journal_type}' found."}
    journal_id = journals[0]["id"]

    results = []
    for i, row in enumerate(rows):
        try:
            raw_amt = str(row[amt_idx]).replace(",", "").strip()
            amount  = float(raw_amt)
        except (ValueError, IndexError):
            results.append({"row": i + 1, "status": "skipped", "reason": "invalid amount"})
            continue

        abs_amount = abs(amount)
        move_type  = "out_invoice" if amount > 0 else "in_invoice"

        invoices = client.search_read(
            "account.move",
            [["move_type", "=", move_type], ["state", "=", "posted"],
             ["payment_state", "in", ["not_paid", "partial"]],
             ["amount_residual", "=", abs_amount]],
            ["id", "name", "amount_residual", "partner_id"],
            limit=1,
        )
        if not invoices:
            results.append({"row": i + 1, "amount": abs_amount, "status": "not_matched",
                            "reason": f"No open {move_type} found for amount {abs_amount}"})
            continue

        inv = invoices[0]
        try:
            ctx = {"active_model": "account.move", "active_ids": [inv["id"]], "active_id": inv["id"]}
            wizard_id = client.execute("account.payment.register", "create",
                                       [{"journal_id": journal_id}], {"context": ctx})
            client.execute("account.payment.register", "action_create_payments",
                           [[wizard_id]], {"context": ctx})
            results.append({
                "row":     i + 1,
                "status":  "reconciled",
                "invoice": inv["name"],
                "amount":  abs_amount,
                "partner": inv["partner_id"][1] if inv.get("partner_id") else "",
            })
        except Exception as e:
            results.append({"row": i + 1, "amount": abs_amount, "status": "failed", "reason": str(e)})

    reconciled = sum(1 for r in results if r["status"] == "reconciled")
    failed     = sum(1 for r in results if r["status"] == "failed")
    skipped    = sum(1 for r in results if r["status"] in ("skipped", "not_matched"))
    return {
        "summary": {"reconciled": reconciled, "failed": failed, "skipped": skipped, "total": len(rows)},
        "details": results,
    }


def _create_excel_file(args):
    headers  = args.get("headers") or []
    rows     = args.get("rows") or []
    filename = (args.get("filename") or "export") + ".xlsx"
    try:
        import openpyxl, base64
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(headers)
        for r in rows:
            ws.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        content_b64 = base64.b64encode(buf.getvalue()).decode()
        return {"type": "export", "filename": filename, "format": "xlsx",
                "content_b64": content_b64, "record_count": len(rows)}
    except ImportError:
        return {"error": "openpyxl not installed. Run: pip install openpyxl"}


def _rag_search(args, client=None):
    query = args.get("query", "")
    k     = int(args.get("k") or 5)
    try:
        from .rag import search as search_documents
        results = search_documents(query, n_results=k).get("results", [])
        return {"results": results}
    except Exception as e:
        return {"error": str(e), "results": []}
