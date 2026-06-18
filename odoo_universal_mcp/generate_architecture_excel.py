"""
Run this script to generate architecture.xlsx
Usage: python generate_architecture_excel.py
"""
from openpyxl import Workbook
from openpyxl.styles import (
    PatternFill, Font, Alignment, Border, Side, GradientFill
)
from openpyxl.utils import get_column_letter

wb = Workbook()

# ── Color palette ──────────────────────────────────────────────────────────────
C = {
    "dark_bg":   "0F172A",
    "card":      "1E293B",
    "border":    "334155",
    "text":      "E2E8F0",
    "muted":     "94A3B8",
    "ui":        "3B82F6",
    "api":       "8B5CF6",
    "ai":        "F59E0B",
    "odoo":      "10B981",
    "llama":     "EF4444",
    "schema":    "06B6D4",
    "store":     "6366F1",
    "white":     "FFFFFF",
    "black":     "000000",
    "head_row":  "0F2744",
    "alt_row":   "162032",
    "green_lt":  "D1FAE5",
    "blue_lt":   "DBEAFE",
    "yellow_lt": "FEF3C7",
    "purple_lt": "EDE9FE",
    "red_lt":    "FEE2E2",
    "cyan_lt":   "CFFAFE",
    "indigo_lt": "E0E7FF",
}

def fill(hex_color):
    return PatternFill("solid", fgColor=hex_color)

def font(bold=False, color="E2E8F0", size=11, italic=False):
    return Font(bold=bold, color=color, size=size, italic=italic,
                name="Segoe UI")

def center():
    return Alignment(horizontal="center", vertical="center", wrap_text=True)

def left():
    return Alignment(horizontal="left", vertical="center", wrap_text=True)

def thin_border():
    s = Side(style="thin", color="334155")
    return Border(left=s, right=s, top=s, bottom=s)

def set_col_width(ws, col, width):
    ws.column_dimensions[get_column_letter(col)].width = width

def set_row_height(ws, row, height):
    ws.row_dimensions[row].height = height

def header_row(ws, row, cells, bg, fg="FFFFFF", size=12):
    for col, val in enumerate(cells, 1):
        c = ws.cell(row=row, column=col, value=val)
        c.fill = fill(bg)
        c.font = font(bold=True, color=fg, size=size)
        c.alignment = center()
        c.border = thin_border()
    set_row_height(ws, row, 36)

def data_row(ws, row, cells, bg=None, fgs=None, bold_col=None):
    for col, val in enumerate(cells, 1):
        c = ws.cell(row=row, column=col, value=val)
        row_bg = bg or ("1E293B" if row % 2 == 0 else "162032")
        c.fill = fill(row_bg)
        fg_color = fgs[col-1] if fgs and col <= len(fgs) else "E2E8F0"
        c.font = font(bold=(col == bold_col), color=fg_color, size=10)
        c.alignment = left()
        c.border = thin_border()

def title_row(ws, row, text, color, ncols, fg="FFFFFF"):
    ws.merge_cells(start_row=row, start_column=1,
                   end_row=row, end_column=ncols)
    c = ws.cell(row=row, column=1, value=text)
    c.fill = fill(color)
    c.font = font(bold=True, color=fg, size=13)
    c.alignment = center()
    c.border = thin_border()
    set_row_height(ws, row, 40)

def spacer(ws, row, ncols, color="0F172A"):
    ws.merge_cells(start_row=row, start_column=1,
                   end_row=row, end_column=ncols)
    c = ws.cell(row=row, column=1, value="")
    c.fill = fill(color)
    set_row_height(ws, row, 10)


# ══════════════════════════════════════════════════════════════════════════════
# SHEET 1 — OVERVIEW
# ══════════════════════════════════════════════════════════════════════════════
ws1 = wb.active
ws1.title = "📦 Overview"
ws1.sheet_view.showGridLines = False
ws1.sheet_properties.tabColor = "8B5CF6"

# Col widths
for col, w in enumerate([3, 22, 20, 42, 28, 18], 1):
    set_col_width(ws1, col, w)

# Main title
ws1.merge_cells("A1:F1")
c = ws1.cell(row=1, column=1, value="🧠  Odoo AI Assistant — System Architecture")
c.fill = fill("8B5CF6")
c.font = font(bold=True, color="FFFFFF", size=16)
c.alignment = center()
set_row_height(ws1, 1, 52)

ws1.merge_cells("A2:F2")
c = ws1.cell(row=2, column=1, value="CognitiveForce  ·  Full Stack Architecture Reference  ·  2026")
c.fill = fill("1E293B")
c.font = font(color="94A3B8", size=10, italic=True)
c.alignment = center()
set_row_height(ws1, 2, 24)

spacer(ws1, 3, 6)

# Section header
title_row(ws1, 4, "📦  Component Overview — Technologies Used", "1E3A5F", 6)

header_row(ws1, 5,
    ["", "Component", "Technology", "Purpose", "Key Files / Libs", "Color"],
    "334155", size=11)

components = [
    ("🖥️", "Browser UI",         "HTML / CSS / JS",         "Chat interface, file upload, Odoo connect form. Streams AI tokens in real-time via NDJSON/EventSource.",          "index.html, login.html, static/",          C["ui"],    "FFFFFF"),
    ("⚡", "FastAPI Backend",     "FastAPI + Python 3.12",   "Main server. All API endpoints (/chat, /connect, /upload, /download). Tool calling loop. NDJSON streaming.",     "app.py, uvicorn (port 8765)",              C["api"],   "FFFFFF"),
    ("🤖", "DeepSeek AI",         "deepseek-reasoner",       "Core LLM. Reads user prompt + system rules, decides which Odoo tool to call, returns structured tool calls.",    "DeepSeek API, httpx",                      C["ai"],    "000000"),
    ("🧠", "Schema RAG",          "LlamaIndex + HuggingFace","Indexes all Odoo models + fields at connect time. AI searches by natural language — no extra XML-RPC needed.",   "schema_indexer.py, all-MiniLM-L6-v2",     C["schema"],"000000"),
    ("📄", "LlamaParse",          "LlamaCloud API",          "Extracts text from uploaded images, PDFs, DOCX files. Returns markdown so AI can read bills & invoices.",        "llama-parse 0.6.94, LLAMA_CLOUD_API_KEY",  C["llama"], "FFFFFF"),
    ("🟢", "Odoo ERP",            "XML-RPC / xmlrpc.client", "Live Odoo database. OdooClient wraps XML-RPC calls: search, create, write, delete, workflow actions.",           "odoo_client.py",                           C["odoo"],  "FFFFFF"),
    ("💾", "Storage & Logs",      "JSON / NDJSON / CSV",     "Session files, conversation trace logs (traces.jsonl), CSV exports for download.",                               "logs/, sessions_data/, downloads/",        C["store"], "FFFFFF"),
    ("🔐", "Auth & Sessions",     "UUID + users.json",       "Login page, session management. Each Odoo connection = UUID session_id stored in memory + localStorage.",        "users.json, sessions{} dict",              "475569",   "FFFFFF"),
]

for i, (icon, name, tech, purpose, files, bg, fg) in enumerate(components):
    row = 6 + i
    row_bg = "1E293B" if i % 2 == 0 else "162032"
    cells = [icon, name, tech, purpose, files, ""]
    for col, val in enumerate(cells, 1):
        c = ws1.cell(row=row, column=col, value=val)
        if col == 1:
            c.fill = fill(bg)
            c.font = font(bold=True, color=fg, size=13)
            c.alignment = center()
        elif col == 2:
            c.fill = fill(bg)
            c.font = font(bold=True, color=fg, size=11)
            c.alignment = left()
        elif col == 6:
            c.fill = fill(bg)
            c.font = font(color=fg, size=9)
            c.alignment = center()
            ws1.cell(row=row, column=6).value = f"#{bg}"
        else:
            c.fill = fill(row_bg)
            c.font = font(color="E2E8F0" if col == 3 else "94A3B8", size=10,
                          bold=(col == 3))
            c.alignment = left()
        c.border = thin_border()
    set_row_height(ws1, row, 52)

spacer(ws1, 14, 6)

# NDJSON protocol
title_row(ws1, 15, "📡  Streaming Protocol — Browser ↔ Server (NDJSON)", "0E2D4F", 6)
header_row(ws1, 16, ["", "Type", "JSON Format", "When Sent", "Browser Action", ""], "334155")

protocol = [
    ("🔄", "Status",  '{"t": "s", "m": "🔍 Querying account.move…"}',  "During each tool call",           "Show spinner + status text in thinking bar"),
    ("💬", "Chunk",   '{"t": "c", "v": "Here are the vendor bills"}',   "Final answer — 40 chars at a time","Append to chat bubble (typing effect)"),
    ("✅", "End",     '{"t": "e"}',                                       "Stream complete",                 "Stop spinner, render markdown, enable input"),
]

for i, (icon, typ, fmt, when, action) in enumerate(protocol):
    row = 17 + i
    bg = "1E293B" if i % 2 == 0 else "162032"
    for col, (val, color) in enumerate([
        (icon, "FFFFFF"), (typ, "7DD3FC"), (fmt, "7DD3FC"),
        (when, "94A3B8"), (action, "E2E8F0"), ("", "334155")
    ], 1):
        c = ws1.cell(row=row, column=col, value=val)
        c.fill = fill(bg)
        c.font = font(color=color, size=10, bold=(col in (1,2)))
        c.alignment = left()
        c.border = thin_border()
    set_row_height(ws1, row, 36)


# ══════════════════════════════════════════════════════════════════════════════
# SHEET 2 — USER PROMPT FLOW
# ══════════════════════════════════════════════════════════════════════════════
ws2 = wb.create_sheet("💬 Prompt Flow")
ws2.sheet_view.showGridLines = False
ws2.sheet_properties.tabColor = "F59E0B"

for col, w in enumerate([4, 6, 22, 52, 28], 1):
    set_col_width(ws2, col, w)

ws2.merge_cells("A1:E1")
c = ws2.cell(row=1, column=1, value="💬  User Prompt Flow — From Message to Answer")
c.fill = fill("78350F")
c.font = font(bold=True, color="FDE68A", size=15)
c.alignment = center()
set_row_height(ws2, 1, 48)

spacer(ws2, 2, 5)

header_row(ws2, 3,
    ["", "Step", "Layer", "What Happens", "Technical Detail"],
    "334155")

steps = [
    (C["ui"],    "1", "Browser UI",
     "User types message and presses Send",
     "POST /chat  body: {messages:[], session_id, attachment?}"),

    (C["api"],   "2", "FastAPI — Request",
     "Server validates session, picks system prompt, builds message list",
     "system = SYSTEM_WITH_ODOO if odoo else SYSTEM_PLAIN\nbase = [system] + history + [user_msg]"),

    (C["ai"],    "3", "DeepSeek LLM",
     "LLM reads messages + 9 available tools, decides next action",
     "POST api.deepseek.com/chat/completions\n{model, messages, tools:[9 tools], stream:false}"),

    (C["ai"],    "4", "Tool Calling Loop (max 40x)",
     "LLM returns tool_calls → server executes → sends result back",
     "finish_reason='tool_calls' → run tool → append result\nLoop until finish_reason='stop'"),

    (C["schema"],"4a","  ↳ Schema Search",
     "AI finds correct model name from natural language query",
     "odoo_schema_search('purchase requisition')\n→ VectorIndexRetriever → top-5 models"),

    (C["odoo"],  "4b","  ↳ Odoo XML-RPC",
     "Search / create / write / delete / action on live Odoo",
     "OdooClient → xmlrpc.client → models.execute_kw()\n→ returns records / id / True"),

    (C["llama"], "4c","  ↳ LlamaParse (files)",
     "Image / PDF text extracted and injected into context",
     "LlamaParse.aload_data(tmp_file) → markdown text\nInjected as user message content"),

    (C["api"],   "5", "FastAPI — Streaming",
     "Final LLM answer streamed to browser 40 chars at a time",
     'yield {"t":"c","v":"chunk..."} per 40 chars\nEnd: {"t":"e"}'),

    (C["ui"],    "6", "Browser",
     "Chunks appended live to chat bubble — typing effect",
     "EventSource appends each chunk\nMarked as done on {t:e} — render markdown"),

    (C["store"], "7", "Trace Logger",
     "Full conversation trace written to logs/traces.jsonl",
     "trace_id, session_id, prompt, steps[], status\nViewable at /admin/traces"),
]

for i, (color, step, layer, what, detail) in enumerate(steps):
    row = 4 + i
    bg = "1E293B" if i % 2 == 0 else "162032"
    for col, val in enumerate([" ", step, layer, what, detail], 1):
        c = ws2.cell(row=row, column=col, value=val)
        if col == 1:
            c.fill = fill(color)
        elif col == 2:
            c.fill = fill(color)
            c.font = font(bold=True, color="FFFFFF", size=13)
            c.alignment = center()
        elif col == 3:
            c.fill = fill(bg)
            c.font = font(bold=True, color="7DD3FC", size=10)
            c.alignment = left()
        elif col == 4:
            c.fill = fill(bg)
            c.font = font(bold=False, color="E2E8F0", size=10)
            c.alignment = left()
        else:
            c.fill = fill(bg)
            c.font = font(color="94A3B8", size=9, italic=True)
            c.alignment = left()
        c.border = thin_border()
    set_row_height(ws2, row, 44)


# ══════════════════════════════════════════════════════════════════════════════
# SHEET 3 — ALL 9 TOOLS
# ══════════════════════════════════════════════════════════════════════════════
ws3 = wb.create_sheet("🔧 AI Tools")
ws3.sheet_view.showGridLines = False
ws3.sheet_properties.tabColor = "10B981"

for col, w in enumerate([3, 22, 34, 30, 32, 20], 1):
    set_col_width(ws3, col, w)

ws3.merge_cells("A1:F1")
c = ws3.cell(row=1, column=1, value="🔧  All 9 AI Tools — What They Do & When Triggered")
c.fill = fill("064E3B")
c.font = font(bold=True, color="6EE7B7", size=15)
c.alignment = center()
set_row_height(ws3, 1, 48)

spacer(ws3, 2, 6)

header_row(ws3, 3,
    ["", "Tool Name", "What It Does", "Odoo / Backend Call", "When AI Uses It", "Returns"],
    "1A3A2A", fg="6EE7B7")

tools = [
    (C["schema"], "🧠 odoo_schema_search",
     "Semantic search on ALL Odoo models + fields using LlamaIndex VectorStore",
     "LlamaIndex VectorIndexRetriever\n(NO Odoo XML-RPC call)",
     "FIRST call when AI needs an unfamiliar or custom model name",
     "[{model, label, fields[]}]"),

    (C["odoo"], "🔍 odoo_search",
     "Fetch records with domain filter and specific fields",
     "models.execute_kw(model, 'search_read',\n  [domain], {fields, limit, order})",
     "Read any data: invoices, partners, products, orders, employees",
     "List of record dicts"),

    (C["odoo"], "🔢 odoo_count",
     "Count records matching a domain — no data fetched",
     "models.execute_kw(model, 'search_count',\n  [domain])",
     "\"How many invoices?\" — fast count without fetching records",
     "{count: N}"),

    (C["odoo"], "📋 odoo_fields",
     "List all available fields of a model with types + labels",
     "models.execute_kw(model, 'fields_get',\n  [], {attributes:[...]})",
     "Before create/write on unfamiliar model to know exact field names",
     "{field_name: {type, string}}"),

    (C["odoo"], "➕ odoo_create",
     "Create a new record. Supports One2many line items via [[0,0,{...}]]",
     "models.execute_kw(model, 'create',\n  [values_dict])",
     "Create invoice, bill, sale order, purchase order, partner, etc.",
     "{success, id, reference}"),

    (C["odoo"], "✏️ odoo_write",
     "Update existing records by ID list. Supports line edits via [[1,id,{...}]]",
     "models.execute_kw(model, 'write',\n  [ids, values_dict])",
     "Update price, email, status, quantity, any field on existing records",
     "{success, message}"),

    (C["odoo"], "🗑️ odoo_unlink",
     "Permanently delete records by ID. Requires user confirmation first.",
     "models.execute_kw(model, 'unlink',\n  [ids])",
     "Delete draft records. AI always asks user to confirm before calling.",
     "{success, message}"),

    (C["odoo"], "⚡ odoo_action",
     "Call a workflow method on records (confirm, validate, post, cancel…)",
     "models.execute_kw(model, method_name,\n  [ids], kwargs)",
     "Confirm invoice (action_post), validate delivery (button_validate), etc.",
     "{success, result}"),

    (C["store"], "📥 odoo_export",
     "Export records as a downloadable CSV file. Returns a click-able URL.",
     "search_read → write CSV to downloads/\n→ serve via /download/filename.csv",
     "\"Export all invoices to Excel\" or \"Download vendor list as CSV\"",
     "{download_url, count}"),
]

for i, (color, name, what, call, when, returns) in enumerate(tools):
    row = 4 + i
    bg = "1E293B" if i % 2 == 0 else "162032"
    for col, val in enumerate([" ", name, what, call, when, returns], 1):
        c = ws3.cell(row=row, column=col, value=val)
        if col == 1:
            c.fill = fill(color)
        elif col == 2:
            c.fill = fill(bg)
            c.font = font(bold=True, color="7DD3FC", size=10)
            c.alignment = left()
        elif col == 3:
            c.fill = fill(bg)
            c.font = font(color="E2E8F0", size=10)
            c.alignment = left()
        elif col == 4:
            c.fill = fill(bg)
            c.font = font(color="94A3B8", size=9, italic=True)
            c.alignment = left()
        elif col == 5:
            c.fill = fill(bg)
            c.font = font(color="A7F3D0", size=10)
            c.alignment = left()
        else:
            c.fill = fill(bg)
            c.font = font(color="FDE68A", size=9)
            c.alignment = left()
        c.border = thin_border()
    set_row_height(ws3, row, 50)


# ══════════════════════════════════════════════════════════════════════════════
# SHEET 4 — SCHEMA RAG DETAIL
# ══════════════════════════════════════════════════════════════════════════════
ws4 = wb.create_sheet("🧠 Schema RAG")
ws4.sheet_view.showGridLines = False
ws4.sheet_properties.tabColor = "06B6D4"

for col, w in enumerate([4, 8, 30, 52, 28], 1):
    set_col_width(ws4, col, w)

ws4.merge_cells("A1:E1")
c = ws4.cell(row=1, column=1, value="🧠  Schema RAG — How Odoo Models Are Indexed & Discovered")
c.fill = fill("0E4A5A")
c.font = font(bold=True, color="67E8F9", size=15)
c.alignment = center()
set_row_height(ws4, 1, 48)

spacer(ws4, 2, 5)

# How it works
ws4.merge_cells("A3:E3")
c = ws4.cell(row=3, column=1, value="⚙️  How It Works — Step by Step")
c.fill = fill("164E63")
c.font = font(bold=True, color="67E8F9", size=12)
c.alignment = center()
set_row_height(ws4, 3, 32)

header_row(ws4, 4, ["", "Step", "Action", "Detail", "File"], "1A3A44", fg="67E8F9")

rag_steps = [
    (C["odoo"],   "1", "User connects to Odoo",
     "POST /connect → OdooClient authenticates via XML-RPC common.authenticate() → returns uid",
     "app.py: /connect endpoint"),
    (C["api"],    "2", "Background thread starts",
     "schema_indexer.build_for_session(session_id, client) called immediately after connect. Non-blocking — user can chat right away.",
     "app.py → schema_indexer.py"),
    (C["odoo"],   "3", "Fetch all models (1 XML-RPC call)",
     "ir.model search: domain=[transient=False], fields=[name, model, info], limit=2000\nReturns all standard + custom modules",
     "schema_indexer.py: build()"),
    (C["odoo"],   "4", "Fetch all fields (1 XML-RPC call)",
     "ir.model.fields search: stored=True, ttype not in [o2m, ref], limit=20000\nGrouped by model_id in memory",
     "schema_indexer.py: build()"),
    (C["schema"], "5", "Build LlamaIndex Documents",
     "One Document per model:\n  Model: account.move\n  Label: Journal Entry / Invoice\n  Fields: name (Char), partner_id (Many2one), amount_total (Monetary)...",
     "schema_indexer.py: Document(text=...)"),
    (C["schema"], "6", "Embed with HuggingFace",
     "all-MiniLM-L6-v2 (91MB, local, no API cost)\nEach document → 384-dim vector stored in VectorStoreIndex in memory",
     "llama-index-embeddings-huggingface"),
    (C["ai"],     "7", "AI calls odoo_schema_search",
     "Example: odoo_schema_search(query='purchase requisition')\nVectorIndexRetriever finds top-5 matching model Documents\nReturns: [{model:'purchase.req.custom', label:'Purchase Req', fields:[...]}]",
     "app.py: event_stream handler"),
    (C["odoo"],   "8", "AI uses exact model name",
     "No guessing, no ir.model XML-RPC call needed\nodoo_search('purchase.req.custom', domain=[], fields=[...])\nFields list from schema also used directly",
     "app.py: run_odoo_tool()"),
]

for i, (color, step, action, detail, file_) in enumerate(rag_steps):
    row = 5 + i
    bg = "1E293B" if i % 2 == 0 else "162032"
    for col, val in enumerate([" ", step, action, detail, file_], 1):
        c = ws4.cell(row=row, column=col, value=val)
        if col == 1:
            c.fill = fill(color)
        elif col == 2:
            c.fill = fill(color)
            c.font = font(bold=True, color="FFFFFF", size=13)
            c.alignment = center()
        elif col == 3:
            c.fill = fill(bg)
            c.font = font(bold=True, color="67E8F9", size=10)
            c.alignment = left()
        elif col == 4:
            c.fill = fill(bg)
            c.font = font(color="E2E8F0", size=9)
            c.alignment = left()
        else:
            c.fill = fill(bg)
            c.font = font(color="94A3B8", size=9, italic=True)
            c.alignment = left()
        c.border = thin_border()
    set_row_height(ws4, row, 52)

spacer(ws4, 13, 5)

# Benefits table
ws4.merge_cells("A14:E14")
c = ws4.cell(row=14, column=1, value="✅  Benefits — Before vs After Schema RAG")
c.fill = fill("14532D")
c.font = font(bold=True, color="6EE7B7", size=12)
c.alignment = center()
set_row_height(ws4, 14, 32)

header_row(ws4, 15, ["", "Scenario", "Before (without RAG)", "After (with RAG)", "Steps Saved"],
           "1A3A2A", fg="6EE7B7")

before_after = [
    ("Custom module search",
     "odoo_search ir.model → found model → odoo_fields → odoo_search  (3-4 extra calls)",
     "odoo_schema_search → instant model + fields  (1 call, no XML-RPC)",
     "2-3 steps"),
    ("Bill creation",
     "~36 steps: account search (5→20→50→100), product retry 4x, ir.model lookup",
     "~8-10 steps: schema gives model+fields, account limit=200, 1 product search",
     "~26 steps"),
    ("Approval workflow",
     "4-5 ir.model searches to find custom approval model name",
     "1 odoo_schema_search returns model + all relevant fields",
     "3-4 calls"),
    ("Unknown field names",
     "odoo_fields call after every model discovery",
     "Fields included in schema search result — no extra call",
     "1 call per model"),
]

for i, (scenario, before, after, saved) in enumerate(before_after):
    row = 16 + i
    bg = "1E293B" if i % 2 == 0 else "162032"
    for col, (val, clr) in enumerate([
        (" ", "E2E8F0"), (scenario, "E2E8F0"), (before, "FCA5A5"),
        (after, "6EE7B7"), (saved, "FDE68A")
    ], 1):
        c = ws4.cell(row=row, column=col, value=val)
        c.fill = fill(C["schema"] if col == 1 else bg)
        c.font = font(color=clr, size=10, bold=(col == 2))
        c.alignment = left()
        c.border = thin_border()
    set_row_height(ws4, row, 44)


# ══════════════════════════════════════════════════════════════════════════════
# SHEET 5 — FILE STRUCTURE
# ══════════════════════════════════════════════════════════════════════════════
ws5 = wb.create_sheet("📁 Files")
ws5.sheet_view.showGridLines = False
ws5.sheet_properties.tabColor = "6366F1"

for col, w in enumerate([4, 28, 18, 52, 22], 1):
    set_col_width(ws5, col, w)

ws5.merge_cells("A1:E1")
c = ws5.cell(row=1, column=1, value="📁  Project File Structure")
c.fill = fill("312E81")
c.font = font(bold=True, color="C7D2FE", size=15)
c.alignment = center()
set_row_height(ws5, 1, 48)

spacer(ws5, 2, 5)

header_row(ws5, 3, ["", "File / Folder", "Type", "Purpose", "Key Content"],
           "2D2B5A", fg="C7D2FE")

files = [
    (C["api"],    "app.py",             "Python — Main",
     "FastAPI application. All HTTP endpoints, tool calling loop, streaming, system prompts, trace logger, LlamaParse integration.",
     "ODOO_TOOLS, SYSTEM_WITH_ODOO, event_stream(), run_odoo_tool()"),
    (C["schema"], "schema_indexer.py",  "Python — RAG",
     "LlamaIndex schema RAG module. Builds VectorStoreIndex from Odoo models+fields. Per-session index registry.",
     "OdooSchemaIndex, build(), search(), build_for_session()"),
    (C["odoo"],   "odoo_client.py",     "Python — Client",
     "XML-RPC wrapper for Odoo. OdooClient class with all CRUD + action methods. Timeout handling.",
     "search_read, create, write, unlink, call_method, fields_get"),
    (C["api"],    "server.py",          "Python — MCP",
     "Legacy FastMCP server for MCP client compatibility. Simple chat tool via DeepSeek.",
     "FastMCP, chat(), clear_history()"),
    (C["ui"],     "index.html",         "HTML/JS — UI",
     "Main chat interface. Real-time streaming via fetch+ReadableStream, file upload, Odoo connect form, markdown rendering.",
     "chat UI, EventSource, file drop zone"),
    (C["ui"],     "login.html",         "HTML — Auth",
     "Login page. POST to /login, receives session cookie.",
     "username/password form"),
    (C["store"],  ".env",               "Config",
     "All environment variables. API keys, Odoo defaults, server config.",
     "DEEPSEEK_API_KEY, LLAMA_CLOUD_API_KEY, ODOO_*, SERVER_PORT"),
    (C["store"],  "users.json",         "JSON — Auth",
     "User accounts for login. Username, password, admin flag.",
     "[{username, password, is_admin}]"),
    (C["store"],  "logs/traces.jsonl",  "NDJSON — Logs",
     "Conversation traces. One JSON per line. Full tool call history.",
     "trace_id, session_id, prompt, steps[], status"),
    (C["store"],  "sessions_data/",     "Dir — Sessions",
     "Persistent session JSON files. Chat history survives server restart.",
     "session_{id}.json"),
    (C["store"],  "downloads/",         "Dir — Exports",
     "CSV exports from odoo_export tool. Served via /download/{filename}.",
     "*.csv files"),
    (C["ui"],     "static/",            "Dir — Assets",
     "Static files (images, CSS, JS) served at /static/",
     "CognitiveForce.gif, etc."),
    (C["api"],    "requirements.txt",   "Config",
     "Python dependencies.",
     "mcp, httpx, python-dotenv, fastapi, uvicorn, llama-*"),
]

for i, (color, name, typ, purpose, content) in enumerate(files):
    row = 4 + i
    bg = "1E293B" if i % 2 == 0 else "162032"
    for col, val in enumerate([" ", name, typ, purpose, content], 1):
        c = ws5.cell(row=row, column=col, value=val)
        if col == 1:
            c.fill = fill(color)
        elif col == 2:
            c.fill = fill(bg)
            c.font = font(bold=True, color="7DD3FC", size=10)
            c.alignment = left()
        elif col == 3:
            c.fill = fill(bg)
            c.font = font(color="FDE68A", size=9, italic=True)
            c.alignment = left()
        elif col == 4:
            c.fill = fill(bg)
            c.font = font(color="E2E8F0", size=10)
            c.alignment = left()
        else:
            c.fill = fill(bg)
            c.font = font(color="94A3B8", size=9)
            c.alignment = left()
        c.border = thin_border()
    set_row_height(ws5, row, 44)

# ── Save ──────────────────────────────────────────────────────────────────────
out = "architecture.xlsx"
wb.save(out)
print(f"✅ Saved: {out}")
