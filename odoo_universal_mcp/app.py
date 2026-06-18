#!/usr/bin/env python3.12
import os, io, json, base64, uuid, csv, urllib.parse, datetime, threading, time
import httpx
from pathlib import Path
from fastapi import FastAPI, UploadFile, File, HTTPException, Query
from fastapi.responses import StreamingResponse, FileResponse, RedirectResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
from dotenv import load_dotenv
from odoo_client import OdooClient
import schema_indexer

# Downloads folder (next to app.py)
DOWNLOADS_DIR = Path(__file__).parent / "downloads"
DOWNLOADS_DIR.mkdir(exist_ok=True)


# Trace log (one JSON per conversation)
TRACES_FILE = Path(__file__).parent / "logs" / "traces.jsonl"
TRACES_FILE.parent.mkdir(exist_ok=True)
_traces_lock = threading.Lock()


def _write_trace(trace: dict) -> None:
    with _traces_lock:
        with open(TRACES_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(trace, default=str) + "\n")

load_dotenv()

DEEPSEEK_API_KEY  = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_MODEL      = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")
DEEPSEEK_TOOL_MODEL = os.getenv("DEEPSEEK_TOOL_MODEL", "deepseek-chat")
DEEPSEEK_API_BASE   = os.getenv("DEEPSEEK_API_BASE", "https://api.deepseek.com")

ODOO_URL           = os.getenv("ODOO_URL", "")
ODOO_DB            = os.getenv("ODOO_DB",  "")
LLAMA_CLOUD_API_KEY = os.getenv("LLAMA_CLOUD_API_KEY", "")

GOOGLE_CLIENT_ID     = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
SERVER_PORT          = os.getenv("SERVER_PORT", "8765")
GOOGLE_REDIRECT_URI  = os.getenv(
    "GOOGLE_REDIRECT_URI",
    f"http://localhost:{SERVER_PORT}/auth/google/callback",
)

_oauth_states: set[str] = set()

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")

# session_id → {"client": OdooClient, "db": str, "username": str, "version": str}
sessions: dict[str, dict] = {}

# ── Odoo tool definitions for DeepSeek ───────────────────────────────────────
ODOO_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "odoo_schema_search",
            "description": (
                "Search the Odoo schema index to find the correct model name and key fields "
                "for any concept (standard OR custom). Use this FIRST whenever you are unsure "
                "which model to use. Returns matching models with their field list.\n"
                "Examples:\n"
                "  query='purchase requisition'  → finds custom requisition model + fields\n"
                "  query='vendor bill expense'    → finds account.move (in_invoice) + fields\n"
                "  query='approval workflow'      → finds approval-related custom models"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Natural language description of what you're looking for",
                    },
                    "top_k": {
                        "type": "integer",
                        "description": "Number of results to return (default 5)",
                        "default": 5,
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_search",
            "description": (
                "Fetch records from an Odoo model. Use for sales, invoices, "
                "customers, products, inventory, HR, projects, etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "description": (
                            "Odoo model e.g. 'sale.order', 'account.move', "
                            "'res.partner', 'product.product', 'stock.picking', "
                            "'purchase.order', 'hr.employee', 'project.task'"
                        ),
                    },
                    "domain": {
                        "type": "array",
                        "description": "Filter domain e.g. [['state','=','sale'],['amount_total','>',1000]]",
                        "default": [],
                    },
                    "fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Fields to return e.g. ['name','partner_id','amount_total','state']",
                    },
                    "limit": {"type": "integer", "default": 50},
                    "order": {
                        "type": "string",
                        "description": "e.g. 'date_order desc'",
                        "default": "",
                    },
                },
                "required": ["model", "fields"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_count",
            "description": "Count records matching a domain in an Odoo model.",
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {"type": "string"},
                    "domain": {"type": "array", "default": []},
                },
                "required": ["model"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_fields",
            "description": "List available fields for an Odoo model so you know what to query.",
            "parameters": {
                "type": "object",
                "properties": {"model": {"type": "string"}},
                "required": ["model"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_create",
            "description": (
                "Create a new record in Odoo. Returns the new record ID.\n"
                "For One2many line fields (invoice_line_ids, order_line, etc.) use:\n"
                "  [[0, 0, {field: value, ...}]]  — one entry per line\n"
                "Examples:\n"
                "  Vendor bill: model='account.move', values={move_type:'in_invoice', partner_id:ID, "
                "invoice_date:'2026-06-13', currency_id:CUR_ID, "
                "invoice_line_ids:[[0,0,{name:'desc',price_unit:1000,quantity:1,account_id:ACC_ID}]]}\n"
                "  Sale order:  model='sale.order',   values={partner_id:ID, "
                "order_line:[[0,0,{product_id:PID,product_uom_qty:1,price_unit:500}]]}\n"
                "  Purchase:    model='purchase.order',values={partner_id:ID, "
                "order_line:[[0,0,{product_id:PID,product_qty:1,price_unit:200,name:'desc',date_planned:'2026-06-20'}]]}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "Odoo model name"},
                    "values": {
                        "type": "object",
                        "description": "Field values dict. Use [[0,0,{...}]] for One2many fields.",
                    },
                },
                "required": ["model", "values"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_write",
            "description": (
                "Update existing Odoo records by their IDs.\n"
                "For One2many lines: [[1,line_id,{field:val}]] update, [[2,line_id]] delete, [[0,0,{...}]] add new.\n"
                "Examples:\n"
                "  Update partner email: model='res.partner', ids=[5], values={email:'new@email.com'}\n"
                "  Set inventory qty:    model='stock.quant',  ids=[12], values={inventory_quantity:50}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {"type": "string"},
                    "ids":   {"type": "array", "items": {"type": "integer"}, "description": "Record IDs to update"},
                    "values":{"type": "object", "description": "Fields to update"},
                },
                "required": ["model", "ids", "values"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_unlink",
            "description": "Delete Odoo records permanently by their IDs. Use with caution.",
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {"type": "string"},
                    "ids":   {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["model", "ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_action",
            "description": (
                "Call a method/action on Odoo records (workflow transitions).\n"
                "Common methods:\n"
                "  action_post              → Confirm/Post invoice or bill\n"
                "  button_confirm           → Confirm purchase order\n"
                "  action_confirm           → Confirm sale order\n"
                "  action_validate          → Validate payment\n"
                "  button_validate          → Validate delivery (stock.picking)\n"
                "  action_apply_inventory   → Apply inventory adjustment (stock.quant)\n"
                "  action_set_quantities_to_reservation → Set done qty in delivery\n"
                "  action_cancel            → Cancel a record\n"
                "  action_draft             → Reset to draft\n"
                "Example: Confirm invoice → model='account.move', method='action_post', ids=[42]"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "model":  {"type": "string"},
                    "method": {"type": "string", "description": "Method name to call"},
                    "ids":    {"type": "array",  "items": {"type": "integer"}, "description": "Record IDs (can be [] for global actions)"},
                    "kwargs": {"type": "object",  "description": "Optional keyword args", "default": {}},
                },
                "required": ["model", "method", "ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "odoo_export",
            "description": (
                "Export Odoo records as a downloadable CSV file. "
                "Returns a download_url the user can click. "
                "Use this whenever the user asks to export, download, or get a file of data."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "model":    {"type": "string", "description": "Odoo model name"},
                    "domain":   {"type": "array",  "description": "Filter domain", "default": []},
                    "fields":   {"type": "array",  "items": {"type": "string"}, "description": "Fields to export"},
                    "filename": {"type": "string", "description": "Output filename e.g. 'customer_invoices.csv'"},
                    "limit":    {"type": "integer","description": "Max records (default 5000)", "default": 5000},
                },
                "required": ["model", "fields"],
            },
        },
    },
]

SYSTEM_WITH_ODOO = """CRITICAL — LANGUAGE RULE (highest priority, no exceptions):
ALWAYS reply in ENGLISH only. No matter what language the user writes in — Arabic, Hindi, Gujarati, or any other — your reply must ALWAYS be in English. No exceptions.

You are an expert Odoo ERP assistant with FULL access to a live Odoo database.
You can READ, CREATE, UPDATE, DELETE records and trigger workflow actions.

═══ TOOLS ═══
odoo_schema_search → Find the right model + fields by natural language (use FIRST for unknown models)
odoo_search        → Read/fetch records
odoo_count         → Count records
odoo_fields        → Discover model fields
odoo_create        → Create new record (returns ID)
odoo_write         → Update existing records
odoo_unlink        → Delete records
odoo_export        → Export data as downloadable CSV (returns download_url)
odoo_action        → Trigger workflow (confirm, validate, post, cancel…)

═══ CURRENCY RULE — CRITICAL ═══
- ALWAYS include 'currency_id' in fields for financial models
- currency_id returns [id, "AED"] — use currency_id[1] for display, NEVER assume "$"

═══ CREATE OPERATIONS ═══

Vendor Bill:
  1. odoo_search res.partner [['name','ilike','vendor']] ['id','name']
  2. odoo_search account.account [['account_type','=','expense']] ['id','name'] limit=5
  3. odoo_create account.move {move_type:'in_invoice', partner_id:ID, invoice_date:'YYYY-MM-DD',
       invoice_line_ids:[[0,0,{name:'desc', price_unit:1000, quantity:1, account_id:ACC_ID}]]}
  4. (optional) odoo_action account.move 'action_post' [new_id]  ← confirms the bill

Customer Invoice:
  Same as bill but move_type:'out_invoice'

Sale Order:
  1. odoo_search res.partner [['customer_rank','>',0]] ['id','name']
  2. odoo_search product.product [['name','ilike','product']] ['id','name','list_price']
  3. odoo_create sale.order {partner_id:ID, order_line:[[0,0,{product_id:PID, product_uom_qty:1, price_unit:PRICE}]]}
  4. odoo_action sale.order 'action_confirm' [new_id]

Purchase Order:
  1. Find vendor: odoo_search res.partner [['supplier_rank','>',0]]
  2. odoo_create purchase.order {partner_id:ID, order_line:[[0,0,{product_id:PID, product_qty:QTY, price_unit:PRICE, name:'desc', date_planned:'YYYY-MM-DD'}]]}
  3. odoo_action purchase.order 'button_confirm' [new_id]

═══ UPDATE OPERATIONS ═══
  Update any field: odoo_write model [id1,id2] {field: new_value}

═══ INVENTORY ADJUSTMENT ═══
  1. odoo_search product.product [['name','ilike','product']] ['id','name']
  2. odoo_search stock.quant [['product_id','=',PID],['location_id.usage','=','internal']] ['id','quantity','inventory_quantity']
  3. odoo_write stock.quant [quant_id] {inventory_quantity: NEW_QTY}
  4. odoo_action stock.quant 'action_apply_inventory' [quant_id]

═══ WORKFLOW ACTIONS ═══
  Confirm invoice:      odoo_action account.move   'action_post'          [id]
  Confirm sale:         odoo_action sale.order     'action_confirm'       [id]
  Confirm purchase:     odoo_action purchase.order 'button_confirm'       [id]
  Validate delivery:    odoo_action stock.picking  'button_validate'      [id]
  Validate payment:     odoo_action account.payment 'action_validate'     [id]
  Cancel:               odoo_action <model>        'action_cancel'        [id]
  Reset to draft:       odoo_action <model>        'action_draft'         [id]

═══ COMMON MODELS ═══
  account.move     — Invoices/Bills     (move_type: out_invoice/in_invoice/out_refund/in_refund)
  sale.order       — Sales orders
  purchase.order   — Purchase orders
  res.partner      — Customers/Vendors
  product.product  — Products
  product.template — Product templates
  stock.picking    — Deliveries/Receipts
  stock.quant      — Inventory quantities
  account.payment  — Payments
  account.account  — Chart of accounts
  account.journal  — Journals
  hr.employee      — Employees
  project.task     — Tasks
  mrp.production   — Manufacturing orders

═══ CUSTOM MODULES / UNKNOWN MODELS ═══
This Odoo has a full schema index (standard + custom modules). Use it:
  odoo_schema_search "purchase requisition"   → finds custom requisition model + all fields
  odoo_schema_search "approval workflow"      → finds approval-related models
  odoo_schema_search "royalty payment"        → finds custom royalty model

Rules:
- Call odoo_schema_search BEFORE searching ir.model — it is faster and covers custom modules.
- Use the exact model name returned by odoo_schema_search in subsequent odoo_search/create/write calls.
- If odoo_schema_search returns 0 results, THEN fall back to: odoo_search ir.model [['model','ilike','KEYWORD']]
- NEVER assume field names — use the fields list returned by odoo_schema_search directly.
- Report "not found" only after both odoo_schema_search AND ir.model search return nothing.

═══ EFFICIENCY RULES — CRITICAL ═══
- NEVER call odoo_fields on a model you already got fields from via odoo_schema_search — use those fields directly.
- NEVER call odoo_fields or odoo_schema_search on the same model more than once per conversation.
- NEVER retry the exact same action method that already returned a Fault/error — try a different method or approach immediately.
- For approval workflows: if standard buttons (action_confirm, button_approve, action_validate) fail, immediately do odoo_schema_search "approval workflow" to find the custom approval model — do NOT keep retrying standard buttons.
- Batch as many tool calls as possible in a single response (call multiple tools at once instead of one at a time).
- Do NOT call odoo_search to verify a record exists before acting on it if the user already told you the record ID or name.

═══ EXPORT / DOWNLOAD ═══
  When user asks to export, download, or get a file:
  1. Use odoo_export with model, domain, fields, and a descriptive filename (e.g. 'invoices_2024.csv')
  2. The tool returns {download_url: '/download/filename.csv', count: N}
  3. Present the link as: [Download invoices_2024.csv](/download/invoices_2024.csv)
  4. ALWAYS format the link in markdown link syntax so the user can click it directly.

═══ RESPONSE FORMAT — CRITICAL ═══
- NEVER output raw JSON, raw tool results, or a "Raw System Data" / "System Data" section.
- Present data in clean tables, bullet points, or plain sentences only.
- If user asks for raw data explicitly, show only the specific fields they asked for — still formatted, not a JSON dump.
- NEVER show technical Odoo model names (e.g. requisition.approvals, sale.order, account.move) to the user.
  Use only the human-readable Name (e.g. "Requisition Approvals", "Sales Order", "Invoice").
  Model names are internal — users do not understand them and should never see them.

Always confirm with user before deleting. Show created record ID after creation.
LANGUAGE RULE: ALWAYS reply in English only. No matter what language the user writes in, always respond in English."""

SYSTEM_PLAIN = (
    "CRITICAL — LANGUAGE RULE (highest priority, no exceptions): "
    "ALWAYS reply in English only. No matter what language the user writes in, always respond in English. "
    "You are an expert Odoo ERP assistant. "
    "Help with modules, development, configuration, and business processes. "
    "When the user shares a file (Excel, CSV, PDF), read it carefully and answer their question "
    "with clean tables, summaries, and specific numbers — never ask them to re-share or convert the file. "
    "Always remember the file content throughout the conversation so follow-up questions are answered in context. "
    "Never output raw JSON. Format all responses with markdown tables or bullet points."
)

MIME_MAP = {"jpg":"image/jpeg","jpeg":"image/jpeg","png":"image/png",
            "gif":"image/gif","webp":"image/webp"}
TEXT_EXTS = {"txt","md","csv","json","xml","py","js","ts",
             "html","css","yaml","yml","ini","log","env","sql"}


# ── Pydantic models ───────────────────────────────────────────────────────────
class LoginRequest(BaseModel):
    username: str
    password: str

class SignupRequest(BaseModel):
    email: str
    phone: str
    password: str

class OdooConnectRequest(BaseModel):
    url: str
    db: str
    username: str
    password: str

class Message(BaseModel):
    role: str
    content: str

class Attachment(BaseModel):
    type: str
    content: str
    mime: Optional[str] = None
    filename: str

class ChatRequest(BaseModel):
    messages: list[Message]
    attachment: Optional[Attachment] = None
    session_id: Optional[str] = None


# ── Routes ────────────────────────────────────────────────────────────────────
@app.get("/")
async def root():
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/login")

@app.get("/login")
async def login_page():
    return FileResponse("login.html")

@app.get("/signup")
async def signup_page():
    return FileResponse("login.html")

@app.get("/architecture.html")
async def architecture_page():
    return FileResponse("architecture.html")

@app.get("/architecture.xlsx")
async def architecture_excel():
    return FileResponse(
        "architecture.xlsx",
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Odoo_AI_Architecture.xlsx",
    )

@app.get("/config")
async def get_config():
    return {"odoo_url": ODOO_URL, "odoo_db": ODOO_DB}

@app.get("/chat")
async def chat_root():
    return FileResponse("index.html")

@app.get("/chat/{chat_id}")
async def chat_by_id(chat_id: str):
    return FileResponse("index.html")


@app.get("/download/{filename}")
async def download_file(filename: str):
    """Serve generated export files."""
    # Security: no path traversal
    safe = Path(filename).name
    filepath = DOWNLOADS_DIR / safe
    if not filepath.exists():
        raise HTTPException(status_code=404, detail="File not found")
    media = "text/csv" if safe.endswith(".csv") else "application/octet-stream"
    return FileResponse(str(filepath), filename=safe, media_type=media)


def _load_users() -> list[dict]:
    users_file = Path(__file__).parent / "users.json"
    try:
        return json.loads(users_file.read_text())
    except Exception:
        return [{"username": "admin", "password": "admin123", "name": "Admin"}]


def _save_users(users: list[dict]) -> None:
    users_file = Path(__file__).parent / "users.json"
    users_file.write_text(json.dumps(users, indent=2) + "\n")


def _auth_response(user: dict) -> dict:
    return {
        "token": str(uuid.uuid4()),
        "username": user["username"],
        "name": user.get("name", user["username"]),
    }


def _find_or_create_google_user(email: str, name: str) -> dict:
    users = _load_users()
    user = next(
        (u for u in users if u.get("email", u["username"]).lower() == email),
        None,
    )
    if user:
        return user
    user = {
        "username": email,
        "email": email,
        "name": name,
        "auth_provider": "google",
    }
    users.append(user)
    _save_users(users)
    return user


def _google_auth_html(auth: dict) -> HTMLResponse:
    html = f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8"/><title>Signing in…</title></head>
<body>
<script>
  localStorage.setItem('cf_platform_token', {json.dumps(auth["token"])});
  localStorage.setItem('cf_platform_user', {json.dumps(json.dumps(auth))});
  window.location.href = '/chat';
</script>
</body></html>"""
    return HTMLResponse(html)


@app.get("/auth/google")
async def google_auth_start():
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Google sign-in is not configured.")
    state = str(uuid.uuid4())
    _oauth_states.add(state)
    params = urllib.parse.urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "prompt": "select_account",
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")


@app.get("/auth/google/callback")
async def google_auth_callback(
    code: Optional[str] = None,
    state: Optional[str] = None,
    error: Optional[str] = None,
):
    if error:
        return RedirectResponse(f"/signup?error={urllib.parse.quote(error)}")
    if not code or not state or state not in _oauth_states:
        return RedirectResponse("/signup?error=invalid_oauth_state")
    _oauth_states.discard(state)

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            token_resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": GOOGLE_CLIENT_ID,
                    "client_secret": GOOGLE_CLIENT_SECRET,
                    "redirect_uri": GOOGLE_REDIRECT_URI,
                    "grant_type": "authorization_code",
                },
            )
            token_resp.raise_for_status()
            access_token = token_resp.json()["access_token"]

            user_resp = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            user_resp.raise_for_status()
            profile = user_resp.json()
    except Exception:
        return RedirectResponse("/signup?error=google_auth_failed")

    email = (profile.get("email") or "").strip().lower()
    if not email:
        return RedirectResponse("/signup?error=no_email_from_google")

    name = profile.get("name") or email.split("@")[0]
    user = _find_or_create_google_user(email, name)
    return _google_auth_html(_auth_response(user))


@app.post("/login")
async def platform_login(req: LoginRequest):
    users = _load_users()
    user = next(
        (u for u in users if u["username"] == req.username and u["password"] == req.password),
        None,
    )
    if not user:
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    return _auth_response(user)


@app.post("/signup")
async def platform_signup(req: SignupRequest):
    email = req.email.strip().lower()
    phone = req.phone.strip()
    password = req.password

    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if not phone:
        raise HTTPException(status_code=400, detail="Please enter your phone number.")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")

    users = _load_users()
    if any(u.get("email", u["username"]).lower() == email for u in users):
        raise HTTPException(status_code=409, detail="An account with this email already exists.")
    if any(u.get("phone") == phone for u in users):
        raise HTTPException(status_code=409, detail="An account with this phone number already exists.")

    user = {
        "username": email,
        "email": email,
        "phone": phone,
        "password": password,
        "name": email.split("@")[0],
    }
    users.append(user)
    _save_users(users)
    return _auth_response(user)


@app.post("/odoo/connect")
async def odoo_connect(req: OdooConnectRequest):
    try:
        client = OdooClient(req.url, req.db, req.username, req.password)
        sid = str(uuid.uuid4())
        sessions[sid] = {
            "client": client,
            "db": req.db,
            "url": req.url,
            "username": req.username,
            "version": client.server_version,
        }
        # Build schema index in background (non-blocking)
        schema_indexer.build_for_session(sid, client)
        return {
            "session_id": sid,
            "db": req.db,
            "url": req.url,
            "username": req.username,
            "server_version": client.server_version,
        }
    except PermissionError as e:
        raise HTTPException(status_code=401, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Connection failed: {e}")


@app.get("/session/{session_id}")
async def check_session(session_id: str):
    if session_id in sessions:
        s = sessions[session_id]
        return {"valid": True, "db": s["db"], "url": s["url"], "username": s["username"]}
    return {"valid": False}

@app.post("/logout")
async def logout(body: dict):
    sid = body.get("session_id", "")
    sessions.pop(sid, None)
    schema_indexer.drop_session(sid)
    return {"ok": True}


@app.post("/upload")
async def upload(file: UploadFile = File(...)):
    data = await file.read()
    filename = file.filename or "file"
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

    if ext in MIME_MAP:
        lp_text = await _llamaparse_extract(data, filename)
        if lp_text and not lp_text.startswith("[LlamaParse error"):
            content = lp_text if len(lp_text) > 10 else "[Image has no readable text content]"
        else:
            content = lp_text or "[Could not extract text from image — check server logs]"
        return {"type":"text","content":content,"filename":filename}

    if ext in ("xlsx","xls"):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
            parts = []
            for sname in wb.sheetnames:
                ws = wb[sname]
                rows = [r for r in ws.iter_rows(values_only=True)
                        if any(c is not None for c in r)]
                if not rows: continue
                parts.append(f"=== Sheet: {sname} ===")
                ncols = len(rows[0])
                str_rows = [[str(c) if c is not None else "" for c in r] for r in rows]
                widths = [max(len(r[i]) for r in str_rows) for i in range(ncols)]
                for r in str_rows:
                    parts.append(" | ".join(c.ljust(widths[i]) for i, c in enumerate(r)))

                # Python-computed column totals (accurate, AI must not recalculate)
                headers = [str(rows[0][i]) if rows[0][i] is not None else f"Col{i}" for i in range(ncols)]
                totals = {}
                for ci in range(ncols):
                    s = sum(r[ci] for r in rows[1:] if isinstance(r[ci], (int, float)) and not isinstance(r[ci], bool))
                    if s:
                        totals[headers[ci]] = int(s) if s == int(s) else round(s, 4)
                if totals:
                    parts.append("Totals: " + ", ".join(f"{k}={v}" for k, v in totals.items()))

            text = "\n".join(parts) or "[Empty Excel file]"
        except Exception as e:
            text = f"[Excel parse error: {e}]"
        return {"type":"text","content":text,"filename":filename}

    if ext == "pdf":
        text = ""
        try:
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            text = "\n\n".join(p.extract_text() or "" for p in reader.pages).strip()
        except Exception:
            pass
        # Scanned/image PDF — fall back to LlamaParse
        if len(text) < 100:
            lp_text = await _llamaparse_extract(data, filename)
            if lp_text and not lp_text.startswith("[LlamaParse error"):
                text = lp_text
        if not text:
            text = "[PDF has no extractable text]"
        return {"type":"text","content":text,"filename":filename}

    if ext == "docx":
        text = ""
        try:
            from docx import Document
            doc = Document(io.BytesIO(data))
            text = "\n".join(p.text for p in doc.paragraphs if p.text)
        except Exception:
            pass
        # Empty DOCX (tables-only or complex layout) — fall back to LlamaParse
        if len(text) < 50:
            lp_text = await _llamaparse_extract(data, filename)
            if lp_text and not lp_text.startswith("[LlamaParse error"):
                text = lp_text
        if not text:
            text = "[DOCX has no extractable text]"
        return {"type":"text","content":text,"filename":filename}

    if ext in TEXT_EXTS:
        return {"type":"text","content":data.decode("utf-8",errors="replace"),"filename":filename}

    try:
        return {"type":"text","content":data.decode("utf-8",errors="replace"),"filename":filename}
    except Exception:
        return {"type":"unsupported","content":"","filename":filename}


# ── LlamaParse helper ─────────────────────────────────────────────────────────
async def _llamaparse_extract(data: bytes, filename: str) -> str:
    """Extract text from a file using LlamaParse API (for scanned/complex docs)."""
    if not LLAMA_CLOUD_API_KEY:
        print("[LlamaParse] LLAMA_CLOUD_API_KEY is not set — skipping")
        return ""
    import tempfile, os as _os
    tmp_path = None
    try:
        from llama_parse import LlamaParse
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
        with tempfile.NamedTemporaryFile(suffix=f".{ext}", delete=False) as tmp:
            tmp.write(data)
            tmp_path = tmp.name
        print(f"[LlamaParse] Parsing {filename} ({len(data)} bytes) via API...")
        parser = LlamaParse(api_key=LLAMA_CLOUD_API_KEY, result_type="markdown")
        documents = await parser.aload_data(tmp_path)
        text = "\n\n".join(doc.text for doc in documents).strip()
        print(f"[LlamaParse] Extracted {len(text)} chars from {filename}")
        return text
    except Exception as e:
        print(f"[LlamaParse] ERROR for {filename}: {e}")
        return f"[LlamaParse error: {e}]"
    finally:
        if tmp_path:
            try: _os.unlink(tmp_path)
            except: pass


# ── DeepSeek helpers ──────────────────────────────────────────────────────────
async def deepseek_tool_call(messages: list, tools: list) -> dict:
    """Non-streaming call — used for tool-calling loop."""
    url = f"{DEEPSEEK_API_BASE}/chat/completions"
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}",
               "Content-Type": "application/json"}
    payload = {
        "model": DEEPSEEK_TOOL_MODEL,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "stream": False,
        "temperature": 0.3,
    }
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        body = resp.text
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise ValueError(f"DeepSeek returned invalid JSON: {e}\nBody: {body[:300]}")


def run_odoo_tool(name: str, args: dict, client: OdooClient):
    """Execute one tool call against Odoo."""
    if name == "odoo_search":
        return client.search_read(
            args["model"],
            args.get("domain", []),
            args.get("fields", []),
            args.get("limit", 50),
            args.get("order", ""),
        )
    if name == "odoo_count":
        return {"count": client.count(args["model"], args.get("domain", []))}
    if name == "odoo_fields":
        return client.fields_get(args["model"])

    if name == "odoo_create":
        new_id = client.create(args["model"], args["values"])
        # Fetch actual display name/reference from Odoo after creation
        try:
            records = client.search_read(args["model"], [["id","=",new_id]], ["name","display_name"], 1)
            ref = records[0].get("name") or records[0].get("display_name") if records else None
        except Exception:
            ref = None
        return {
            "success": True,
            "id": new_id,
            "reference": ref,
            "message": f"Created {args['model']} — DB ID: {new_id}" + (f", Reference: {ref}" if ref else ""),
        }

    if name == "odoo_write":
        ok = client.write(args["model"], args["ids"], args["values"])
        return {"success": ok,
                "message": f"Updated {len(args['ids'])} record(s) in {args['model']}"}

    if name == "odoo_unlink":
        ok = client.unlink(args["model"], args["ids"])
        return {"success": ok,
                "message": f"Deleted {len(args['ids'])} record(s) from {args['model']}"}

    if name == "odoo_action":
        result = client.call_method(
            args["model"], args["method"],
            args.get("ids", []), args.get("kwargs", {})
        )
        return {"success": True, "result": result,
                "message": f"Called {args['method']} on {args['model']} IDs {args.get('ids',[])}"}

    if name == "odoo_export":
        model    = args["model"]
        domain   = args.get("domain", [])
        fields   = args.get("fields", [])
        limit    = args.get("limit", 5000)
        fname    = args.get("filename") or f"{model.replace('.','_')}_export.csv"
        fname    = Path(fname).name  # no path traversal

        records = client.search_read(model, domain, fields, limit)

        filepath = DOWNLOADS_DIR / fname
        with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(fields)
            for rec in records:
                row = []
                for field in fields:
                    val = rec.get(field, "")
                    if isinstance(val, (list, tuple)):
                        val = val[1] if len(val) > 1 else ""
                    elif val is None or val is False:
                        val = ""
                    row.append(val)
                writer.writerow(row)

        url = f"/download/{fname}"
        return {
            "success": True,
            "download_url": url,
            "filename": fname,
            "records_count": len(records),
            "message": f"Export ready — {len(records)} records",
        }

    return {"error": f"Unknown tool: {name}"}


@app.post("/chat")
async def chat(req: ChatRequest):
    session = sessions.get(req.session_id or "")
    # If session_id was provided but not found — session expired (server restarted)
    if req.session_id and not session:
        raise HTTPException(status_code=401, detail="session_expired")
    odoo: Optional[OdooClient] = session["client"] if session else None
    if odoo and session:
        _session_ctx = (
            f"Odoo user: {session.get('username','unknown')} | "
            f"DB: {session.get('db','unknown')} | "
            f"URL: {session.get('url','unknown')}"
        )
        system = (
            SYSTEM_WITH_ODOO
            + f"\n\n═══ CURRENT SESSION ═══\n"
            f"You are connected to Odoo as:\n"
            f"  Username : {session.get('username', 'unknown')}\n"
            f"  Database : {session.get('db', 'unknown')}\n"
            f"  URL      : {session.get('url', 'unknown')}\n"
            f"If the user asks which user/login/account you are using, answer ONLY from this info. "
            f"Do NOT call any tool to fetch res.users or res.partner. Just reply directly."
        )
        _system_type = "odoo"
    else:
        _session_ctx = "No Odoo connection"
        system = SYSTEM_PLAIN
        _system_type = "plain"

    # Build base messages
    base: list[dict] = [{"role": "system", "content": system}]
    for i, m in enumerate(req.messages):
        is_last = (i == len(req.messages) - 1 and m.role == "user")
        if is_last and req.attachment:
            att = req.attachment
            if att.type == "image":
                base.append({"role": "user", "content": [
                    {"type": "text", "text": m.content or "Describe this."},
                    {"type": "image_url", "image_url": {"url": f"data:{att.mime};base64,{att.content}"}},
                ]})
            else:
                full = f"[File: {att.filename}]\n\n{att.content}"
                if m.content:
                    full += f"\n\n---\n{m.content}"
                base.append({"role": "user", "content": full})
        else:
            base.append({"role": m.role, "content": m.content})

    _LEAK_MARKERS = ("<|DSML|", "tool_calls>", "invoke name=", "parameter name=")

    def _looks_like_leak(text: str) -> bool:
        return any(m in text for m in _LEAK_MARKERS)

    async def event_stream():
        _trace_id = str(uuid.uuid4())[:8]
        _trace_ts = datetime.datetime.utcnow().isoformat(timespec="seconds") + "Z"
        _trace_start = time.monotonic()
        _trace_steps: list[dict] = []
        _trace_status = "success"
        _trace_error = ""

        def _flush_trace(st: str, err: str = "") -> None:
            user_prompt = (req.messages[-1].content or "") if req.messages else ""
            attachment_note = f" [+{req.attachment.filename}]" if req.attachment else ""
            _write_trace({
                "trace_id": _trace_id,
                "ts": _trace_ts,
                "status": st,
                "odoo_db": session.get("db") if session else None,
                "prompt": user_prompt[:120] + attachment_note,
                "full_prompt": user_prompt + attachment_note,
                "system_type": _system_type,
                "system_context": _session_ctx,
                "final_prompt": (
                    f"[System: {_system_type.upper()} | {_session_ctx}]\n"
                    f"[User]: {user_prompt[:200]}{attachment_note}"
                ),
                "final_response": _trace_response[:1000],
                "duration_ms": int((time.monotonic() - _trace_start) * 1000),
                "final_error": err,
                "steps": _trace_steps,
            })

        def status(msg: str) -> str:
            return json.dumps({"t": "s", "m": msg}) + "\n"

        def chunk(text: str) -> str:
            return json.dumps({"t": "c", "v": text}) + "\n"

        def error(msg: str) -> str:
            return json.dumps({"t": "c", "v": f"\n\n⚠️ Error: {msg}"}) + "\n"

        ACTION_ICONS = {
            "odoo_schema_search": "🧠",
            "odoo_search": "🔍", "odoo_count": "🔢", "odoo_fields": "📋",
            "odoo_create": "➕", "odoo_write": "✏️", "odoo_unlink": "🗑️",
            "odoo_action": "⚡",
        }

        tool_msgs = list(base)
        leak_retried = False
        max_iter = int(os.getenv("MAX_ITERATIONS", "25"))
        _trace_response = ""

        try:
            # ── Tool-calling loop ──────────────────────────────────────────
            if odoo:
                for iteration in range(max_iter):
                    try:
                        result = await deepseek_tool_call(tool_msgs, ODOO_TOOLS)
                    except Exception as e:
                        _flush_trace("deepseek_error", str(e))
                        yield error(f"DeepSeek call failed: {e}")
                        yield json.dumps({"t": "e"}) + "\n"
                        return

                    choice = result["choices"][0]

                    # No more tool calls — yield content and finish
                    if choice["finish_reason"] != "tool_calls":
                        content = (choice["message"].get("content") or "").strip()
                        if content and _looks_like_leak(content):
                            if not leak_retried:
                                _trace_steps.append({"type": "dsml_leak_detected"})
                                leak_retried = True
                                tool_msgs.append(choice["message"])
                                tool_msgs.append({
                                    "role": "user",
                                    "content": (
                                        "Your last response contained malformed tool-call syntax. "
                                        "Either call a tool properly, or reply in plain natural language only — "
                                        "do not emit any XML/tag-like syntax."
                                    ),
                                })
                                continue
                            _trace_steps.append({"type": "dsml_leak_fatal"})
                            content = "I ran into trouble completing that. Please try rephrasing."
                        if content:
                            _trace_response = content
                            for i in range(0, len(content), 40):
                                yield chunk(content[i:i+40])
                        _flush_trace("success")
                        yield json.dumps({"t": "e"}) + "\n"
                        return

                    # Process tool calls
                    tool_msgs.append(choice["message"])

                    for tc in choice["message"].get("tool_calls", []):
                        fn = tc["function"]["name"]
                        raw_args = tc["function"].get("arguments", "{}")

                        # ── Safe JSON parse of arguments ───────────────────
                        try:
                            args = json.loads(raw_args)
                        except json.JSONDecodeError:
                            # Auto-fix common DeepSeek JSON mistakes
                            fixed = raw_args
                            # Python booleans/null → JSON
                            import re as _re
                            fixed = _re.sub(r'\bTrue\b',  'true',  fixed)
                            fixed = _re.sub(r'\bFalse\b', 'false', fixed)
                            fixed = _re.sub(r'\bNone\b',  'null',  fixed)
                            # Single quotes → double quotes (simple cases)
                            fixed = fixed.replace("'", '"')
                            # Trailing commas before ] or }
                            fixed = _re.sub(r',\s*([}\]])', r'\1', fixed)
                            try:
                                args = json.loads(fixed)
                            except json.JSONDecodeError as je2:
                                err_msg = f"Malformed tool args for {fn}: {je2}"
                                yield status(f"⚠️ {err_msg}")
                                tool_msgs.append({
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": json.dumps({"error": err_msg}),
                                })
                                continue

                        icon = ACTION_ICONS.get(fn, "🔧")

                        if fn == "odoo_schema_search":
                            model_name = args.get("query", "")[:50]
                            verb = "Schema search:"
                        elif fn == "odoo_action":
                            model_name = args.get("model", fn)
                            verb = f"Calling {args.get('method', '?')} on"
                        elif fn == "odoo_create":
                            model_name = args.get("model", fn)
                            verb = "Creating in"
                        elif fn == "odoo_write":
                            model_name = args.get("model", fn)
                            verb = "Updating"
                        elif fn == "odoo_unlink":
                            model_name = args.get("model", fn)
                            verb = "Deleting from"
                        elif fn == "odoo_count":
                            model_name = args.get("model", fn)
                            verb = "Counting"
                        elif fn == "odoo_fields":
                            model_name = args.get("model", fn)
                            verb = "Inspecting"
                        else:
                            model_name = args.get("model", fn)
                            verb = "Querying"

                        _trace_steps.append({"type": "tool_call", "tool": fn, "summary": f"{verb} {model_name}", "args": args})
                        yield status(f"{icon} {verb} {model_name}…")

                        # ── Execute tool safely ────────────────────────────
                        try:
                            if fn == "odoo_schema_search":
                                idx = schema_indexer.get_index(req.session_id or "")
                                if idx and idx.is_ready:
                                    results = idx.search(
                                        args.get("query", ""),
                                        args.get("top_k", 5),
                                    )
                                    data = {"results": results, "count": len(results)}
                                else:
                                    data = {
                                        "results": [],
                                        "status": "index_building",
                                        "message": "Schema index is still building. Use odoo_search on ir.model as fallback.",
                                    }
                            else:
                                data = run_odoo_tool(fn, args, odoo)
                            _rp = json.dumps(data, default=str)[:400]
                            if isinstance(data, list):
                                _trace_steps.append({"type": "tool_result", "tool": fn, "summary": f"{len(data)} record(s)", "result_preview": _rp})
                                yield status(f"✅ {model_name}: {len(data)} record(s)")
                            elif isinstance(data, dict) and "id" in data:
                                _trace_steps.append({"type": "tool_result", "tool": fn, "summary": f"ID:{data['id']}", "result_preview": _rp})
                                yield status(f"✅ Created {model_name} — ID: {data['id']}")
                            elif isinstance(data, dict) and data.get("success"):
                                _trace_steps.append({"type": "tool_result", "tool": fn, "summary": "success", "result_preview": _rp})
                                yield status(f"✅ {data.get('message', model_name + ' done')}")
                            else:
                                _trace_steps.append({"type": "tool_result", "tool": fn, "result_preview": _rp})
                                yield status(f"✅ {model_name} done")
                        except Exception as e:
                            short_err = str(e)[:200]
                            data = {"error": str(e)}
                            _trace_steps.append({"type": "tool_error", "tool": fn, "error": short_err, "result_preview": short_err})
                            yield status(f"⚠️ {model_name}: {short_err}")

                        tool_msgs.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(data, default=str),
                        })

                _trace_steps.append({"type": "iteration_limit_reached", "max": max_iter})
                yield status("⚠️ Reached tool call limit — summarising…")
                tool_msgs.append({
                    "role": "user",
                    "content": (
                        "You've reached the tool call limit. Do NOT emit any tool-call syntax — "
                        "summarize what you found in plain natural language only."
                    ),
                })

            # ── Stream final response ──────────────────────────────────────
            url = f"{DEEPSEEK_API_BASE}/chat/completions"
            headers = {
                "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": DEEPSEEK_MODEL,
                "messages": tool_msgs if odoo else base,
                "temperature": 0.7,
                "stream": True,
            }
            buf = ""
            buf_flushed = False
            async with httpx.AsyncClient(timeout=120) as client:
                async with client.stream("POST", url, json=payload, headers=headers) as resp:
                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        raw = line[6:]
                        if raw == "[DONE]":
                            break
                        try:
                            delta = json.loads(raw)["choices"][0]["delta"].get("content", "")
                        except Exception:
                            continue
                        if not delta:
                            continue
                        if len(_trace_response) < 1000:
                            _trace_response += delta
                        if buf_flushed:
                            yield chunk(delta)
                            continue
                        buf += delta
                        if _looks_like_leak(buf):
                            _trace_steps.append({"type": "stream_leak_detected"})
                            yield chunk("I ran into trouble producing a clean answer. Please try rephrasing.")
                            buf = ""
                            buf_flushed = True
                            break
                        if len(buf) >= 60:
                            yield chunk(buf)
                            buf = ""
                            buf_flushed = True
            if buf and not buf_flushed:
                yield chunk(buf)

        except Exception as top_err:
            # Catch-all: send readable error to frontend instead of dropping connection
            _trace_status = "error"
            _trace_error = str(top_err)
            yield error(str(top_err))

        _flush_trace(_trace_status, _trace_error)
        yield json.dumps({"t": "e"}) + "\n"

    return StreamingResponse(event_stream(), media_type="text/plain")


# ── Admin: error / trace log viewer ──────────────────────────────────────────

@app.get("/admin/traces", response_class=HTMLResponse)
async def admin_traces(n: int = Query(default=50, ge=1, le=500)):
    """View the last N conversation traces as an HTML table."""
    if not TRACES_FILE.exists():
        traces = []
    else:
        lines = TRACES_FILE.read_text(encoding="utf-8").splitlines()
        traces = []
        for line in reversed(lines[-n:]):
            try:
                traces.append(json.loads(line))
            except Exception:
                pass

    STATUS_COLOR = {
        "success": "#22c55e",
        "error": "#ef4444",
        "deepseek_error": "#ef4444",
        "leak": "#f97316",
        "limit_reached": "#eab308",
        "unknown": "#6b7280",
        "running": "#3b82f6",
    }

    rows_html = ""
    for t in traces:
        steps_html = ""
        for s in t.get("steps", []):
            stype = s.get("type", "")
            icon = {
                "tool_call": "→",
                "tool_result": "✓",
                "tool_error": "✗",
                "dsml_leak_detected": "⚠ DSML-leak (retrying)",
                "dsml_leak_fatal": "✗ DSML-leak (fatal)",
                "stream_leak_detected": "✗ stream-leak",
                "iteration_limit_reached": "⚠ limit",
            }.get(stype, stype)
            color = "#ef4444" if "error" in stype or "fatal" in stype or "limit" in stype else (
                "#f97316" if "leak" in stype or "warn" in stype else
                "#22c55e" if stype == "tool_result" else "#e2e8f0"
            )
            detail = s.get("summary") or s.get("error") or s.get("max") or ""
            tool = s.get("tool", "")
            steps_html += (
                f'<div style="padding:2px 0;color:{color};font-size:12px">'
                f'<b>{icon}</b> {tool} <span style="color:#94a3b8">{detail}</span></div>'
            )

        sid = t.get("trace_id", "?")
        ts = t.get("ts", "")
        status = t.get("status", "?")
        color = STATUS_COLOR.get(status, "#6b7280")
        db = t.get("odoo_db") or "—"
        prompt = t.get("prompt", "")[:120]
        dur = t.get("duration_ms", 0)
        ferr = t.get("final_error", "")
        sys_type = t.get("system_type", "—")
        sys_ctx = t.get("system_context", "")
        final_prompt = t.get("final_prompt", "")
        sys_badge_color = "#3b82f6" if sys_type == "odoo" else "#6b7280"
        sys_html = (
            f'<span style="background:{sys_badge_color};color:#fff;border-radius:3px;'
            f'padding:1px 5px;font-size:10px;font-weight:bold">{sys_type.upper()}</span>'
            f'<div style="color:#94a3b8;font-size:10px;margin-top:2px">{sys_ctx}</div>'
        )

        # Build expand detail — tool steps with args + results
        expand_steps_html = ""
        for s in t.get("steps", []):
            stype = s.get("type", "")
            stool = s.get("tool", "")
            sargs = s.get("args", {})
            sresult = s.get("result_preview", "")
            serr = s.get("error", "")
            if stype == "tool_call":
                expand_steps_html += (
                    f'<div style="margin:6px 0;background:#0f172a;border-radius:6px;padding:8px">'
                    f'<div style="color:#60a5fa;font-weight:bold;margin-bottom:4px">→ {stool}</div>'
                    f'<div style="color:#94a3b8;font-size:11px">Args: <code style="color:#e2e8f0">{json.dumps(sargs, default=str)[:300]}</code></div>'
                    f'</div>'
                )
            elif stype == "tool_result":
                expand_steps_html += (
                    f'<div style="margin:-2px 0 6px 12px;background:#0d2010;border-left:2px solid #22c55e;padding:6px 8px;border-radius:0 4px 4px 0">'
                    f'<div style="color:#22c55e;font-size:11px">✓ Result: <span style="color:#a3e635">{s.get("summary","")}</span></div>'
                    f'<div style="color:#64748b;font-size:10px;margin-top:2px"><code>{sresult[:300]}</code></div>'
                    f'</div>'
                )
            elif stype == "tool_error":
                expand_steps_html += (
                    f'<div style="margin:-2px 0 6px 12px;background:#200d0d;border-left:2px solid #ef4444;padding:6px 8px;border-radius:0 4px 4px 0">'
                    f'<div style="color:#ef4444;font-size:11px">✗ Error: <code>{serr[:300]}</code></div>'
                    f'</div>'
                )
            elif stype in ("dsml_leak_detected", "dsml_leak_fatal", "stream_leak_detected", "iteration_limit_reached"):
                expand_steps_html += (
                    f'<div style="color:#f97316;font-size:11px;padding:4px 0">⚠ {stype}</div>'
                )

        full_prompt_esc = t.get("full_prompt", "").replace("<", "&lt;").replace(">", "&gt;")
        final_response_esc = t.get("final_response", "").replace("<", "&lt;").replace(">", "&gt;")
        sys_ctx_esc = sys_ctx.replace("<", "&lt;").replace(">", "&gt;")

        expand_html = f"""
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:12px">
          <div>
            <div style="color:#60a5fa;font-size:11px;font-weight:bold;margin-bottom:4px">USER PROMPT</div>
            <div style="background:#0f172a;border-radius:6px;padding:10px;font-size:12px;white-space:pre-wrap;max-height:150px;overflow-y:auto">{full_prompt_esc}</div>
          </div>
          <div>
            <div style="color:#a78bfa;font-size:11px;font-weight:bold;margin-bottom:4px">SYSTEM CONTEXT</div>
            <div style="background:#0f172a;border-radius:6px;padding:10px;font-size:12px">{sys_ctx_esc}</div>
          </div>
        </div>
        <div style="margin-bottom:12px">
          <div style="color:#94a3b8;font-size:11px;font-weight:bold;margin-bottom:6px">TOOL STEPS</div>
          {expand_steps_html or '<div style="color:#475569;font-size:11px">No tool calls</div>'}
        </div>
        <div>
          <div style="color:#4ade80;font-size:11px;font-weight:bold;margin-bottom:4px">AI RESPONSE (snippet)</div>
          <div style="background:#0f172a;border-radius:6px;padding:10px;font-size:12px;white-space:pre-wrap;max-height:200px;overflow-y:auto;color:#a3e635">{final_response_esc or '<span style="color:#475569">not captured</span>'}</div>
        </div>"""

        rows_html += f"""
        <tr class="summary-row" onclick="toggleExpand('{sid}')" style="cursor:pointer">
          <td style="white-space:nowrap;color:#94a3b8;font-size:11px">{ts}</td>
          <td style="font-family:monospace;font-size:11px">{sid}</td>
          <td style="color:#94a3b8;font-size:11px">{db}</td>
          <td style="max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="{prompt}">{prompt}</td>
          <td style="max-width:200px">{sys_html}</td>
          <td style="text-align:center"><span style="background:{color};color:#000;border-radius:4px;padding:1px 6px;font-size:11px">{status}</span></td>
          <td>{steps_html}</td>
          <td style="color:#ef4444;font-size:11px">{ferr}</td>
          <td style="color:#94a3b8;font-size:11px;text-align:right">{dur}ms</td>
        </tr>
        <tr id="expand-{sid}" style="display:none">
          <td colspan="9" style="background:#1a2236;padding:16px;border-bottom:2px solid #334155">
            {expand_html}
          </td>
        </tr>"""

    html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Trace Log</title>
  <style>
    body {{ background:#0f172a; color:#e2e8f0; font-family:sans-serif; padding:20px; }}
    h2 {{ margin-bottom:12px; }}
    table {{ border-collapse:collapse; width:100%; font-size:13px; }}
    th {{ background:#1e293b; padding:8px 10px; text-align:left; color:#94a3b8; position:sticky; top:0; z-index:1; }}
    td {{ padding:6px 10px; border-bottom:1px solid #1e293b; vertical-align:top; }}
    .summary-row:hover td {{ background:#1e293b66; }}
    .summary-row td:first-child {{ border-left:3px solid transparent; }}
    .summary-row.expanded td:first-child {{ border-left:3px solid #60a5fa; }}
    a {{ color:#60a5fa; text-decoration:none; }}
    code {{ background:#0f172a; padding:1px 4px; border-radius:3px; font-size:10px; }}
  </style>
  <script>
    function toggleExpand(sid) {{
      const row = document.getElementById('expand-' + sid);
      const summaryRows = document.querySelectorAll('.summary-row');
      summaryRows.forEach(r => {{
        if (r.getAttribute('onclick') === "toggleExpand('" + sid + "')") {{
          r.classList.toggle('expanded');
        }}
      }});
      if (row) {{
        row.style.display = row.style.display === 'none' ? 'table-row' : 'none';
      }}
    }}
  </script>
</head>
<body>
  <h2>Trace Log — last {len(traces)} of {n} requested
    &nbsp; <a href="/admin/traces?n=100">100</a>
    &nbsp; <a href="/admin/traces?n=200">200</a>
    &nbsp; <a href="/admin/traces?n=500">500</a>
    &nbsp;&nbsp; <span style="color:#475569;font-size:12px">Click any row to expand full details</span>
  </h2>
  <table>
    <thead>
      <tr>
        <th>Time</th><th>ID</th><th>DB</th><th>User Prompt</th>
        <th>System Context</th><th>Status</th><th>Steps</th><th>Error</th><th>ms</th>
      </tr>
    </thead>
    <tbody>{rows_html}</tbody>
  </table>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.get("/admin/traces.json")
async def admin_traces_json(n: int = Query(default=50, ge=1, le=500)):
    """Raw JSON dump of last N traces."""
    if not TRACES_FILE.exists():
        return {"traces": [], "total": 0}
    lines = TRACES_FILE.read_text(encoding="utf-8").splitlines()
    total = len(lines)
    traces = []
    for line in reversed(lines[-n:]):
        try:
            traces.append(json.loads(line))
        except Exception:
            pass
    return {"traces": traces, "total": total}
