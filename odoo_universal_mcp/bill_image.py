"""
Bill / invoice image extraction for vendor bill creation in Odoo.

Pipeline (PaddleOCR + DeepSeek):
  1. PaddleOCR extracts text from image (no Tesseract / no system dependency)
  2. DeepSeek structures OCR text into bill JSON

Why PaddleOCR over Tesseract:
  - Better Arabic / multilingual support (important for UAE/Saudi bills)
  - Pure pip install — no sudo apt install needed on server
  - Better accuracy on real-world invoice photos
  - Handles rotated / skewed images automatically
"""
from __future__ import annotations
import base64
import io
import json
import logging
import re
import uuid

import requests

from .config import cfg

_log = logging.getLogger(__name__)

_IMAGE_STORE: dict[str, dict] = {}
_IMAGE_STORE_FILE = Path(__file__).parent.parent / ".image_store.json"


def _load_image_store():
    global _IMAGE_STORE
    try:
        if _IMAGE_STORE_FILE.exists():
            _IMAGE_STORE = json.loads(_IMAGE_STORE_FILE.read_text())
    except Exception:
        _IMAGE_STORE = {}


def _save_image_store():
    try:
        _IMAGE_STORE_FILE.write_text(json.dumps(_IMAGE_STORE, ensure_ascii=False))
    except Exception:
        pass


_load_image_store()

# ── PaddleOCR singleton (loaded once) ─────────────────────────────────────────
_paddle_ocr = None


def _get_paddle():
    """Lazy-load PaddleOCR — loads model only on first call."""
    global _paddle_ocr
    if _paddle_ocr is None:
        try:
            from paddleocr import PaddleOCR
            # lang='en' works for English + numbers
            # lang='arabic' for Arabic bills — change via PADDLE_LANG env var
            import os
            lang = os.getenv("PADDLE_OCR_LANG", "en")
            _paddle_ocr = PaddleOCR(
                use_angle_cls=True,   # auto-rotate skewed images
                lang=lang,
                use_gpu=False,        # CPU mode — no CUDA needed on server
                show_log=False,       # suppress paddle verbose logs
            )
            _log.info("PaddleOCR loaded — lang=%s", lang)
        except ImportError:
            raise ImportError(
                "PaddleOCR not installed.\n"
                "Run: pip install paddlepaddle paddleocr"
            )
    return _paddle_ocr


# ── Bill JSON prompt ───────────────────────────────────────────────────────────
_BILL_JSON_PROMPT = """You are an invoice/bill data extractor. Read the bill or invoice OCR text and return ONLY valid JSON (no markdown):
{
  "vendor_name": "supplier/vendor company name",
  "vendor_vat": "tax/VAT/TRN number or empty string",
  "invoice_number": "bill/invoice reference number",
  "invoice_date": "YYYY-MM-DD or empty",
  "due_date": "YYYY-MM-DD or empty",
  "currency": "3-letter code e.g. AED, USD, SAR or empty",
  "total_amount": 0.0,
  "tax_amount": 0.0,
  "lines": [
    {"description": "item or service", "quantity": 1.0, "unit_price": 0.0, "amount": 0.0}
  ]
}
Use numbers only for amounts. If only a total is visible, put one line with that amount."""


# ── Image store ────────────────────────────────────────────────────────────────

def store_image(image_id: str, filename: str, b64: str, mime: str):
    _IMAGE_STORE[image_id] = {
        "filename": filename,
        "b64":      b64,
        "mime":     mime or "image/jpeg",
    }
    _save_image_store()


def get_image(image_id: str) -> dict | None:
    entry = _IMAGE_STORE.get(image_id)
    if not entry:
        # Another gunicorn worker may have stored it — reload from disk
        _load_image_store()
        entry = _IMAGE_STORE.get(image_id)
    return entry


# ── Bill create keywords ───────────────────────────────────────────────────────

_BILL_CREATE_KW = (
    "create", "make bill", "make a bill", "add bill", "import bill",
    "import into odoo", "import in odoo", "import to odoo", "enter in odoo",
    "save in odoo", "create vendor", "vendor bill create", "create bill",
    "generate bill", "add to odoo", "banavo", "odoo ma create", "odoo ma banavo",
    "bill create karo", "bill banavo", "vendor bill banavo",
)


def wants_bill_create(message: str) -> bool:
    """True only when user explicitly asks to create/import a vendor bill."""
    msg = (message or "").lower()
    if any(k in msg for k in _BILL_CREATE_KW):
        return True
    if "import" in msg and ("odoo" in msg or "bill" in msg):
        return True
    return False


# ── Formatted output ───────────────────────────────────────────────────────────

def format_bill_extracted(data: dict) -> str:
    """Formatted read-only summary — no Odoo record created."""
    lines = data.get("lines") or []
    rows  = []
    for i, ln in enumerate(lines, 1):
        desc  = ln.get("description") or ln.get("name") or "—"
        qty   = ln.get("quantity",   1)
        price = ln.get("unit_price") or ln.get("amount") or 0
        amt   = ln.get("amount")     or (float(qty) * float(price))
        rows.append(f"| {i} | {desc} | {qty} | {price} | {amt} |")

    table = (
        "| # | Description | Qty | Unit Price | Amount |\n"
        "|---|-------------|-----|------------|--------|\n" + "\n".join(rows)
        if rows else "_No line items detected._"
    )
    currency = data.get("currency") or ""
    total    = data.get("total_amount", "")
    total_s  = f"{currency} {total}".strip() if total != "" else "—"

    return "\n".join([
        "Here is the data read from your bill image:\n",
        f"**Vendor:** {data.get('vendor_name') or '—'}",
        f"**VAT/TRN:** {data.get('vendor_vat') or '—'}",
        f"**Invoice #:** {data.get('invoice_number') or '—'}",
        f"**Invoice date:** {data.get('invoice_date') or '—'}",
        f"**Due date:** {data.get('due_date') or '—'}",
        f"**Currency:** {currency or '—'}",
        f"**Total:** {total_s}",
        f"**Tax:** {data.get('tax_amount') if data.get('tax_amount') is not None else '—'}",
        "\n**Line items:**\n" + table,
        '\n_No vendor bill was created. Say **"create this vendor bill in Odoo"** to save it._',
    ])


# ── OCR availability check ─────────────────────────────────────────────────────

def ocr_available() -> tuple[bool, str]:
    """Return (ok, message) for PaddleOCR readiness."""
    try:
        import paddleocr  # noqa: F401
        import paddle     # noqa: F401
        return True, "ok"
    except ImportError:
        return False, "Run: pip install paddlepaddle paddleocr"


# ── JSON parser ────────────────────────────────────────────────────────────────

def _parse_json_response(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$",          "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            return json.loads(m.group(0))
        raise


# ── PaddleOCR extraction ───────────────────────────────────────────────────────

def _ocr_bytes(raw: bytes) -> str:
    """
    Run PaddleOCR on image bytes and return extracted text.
    PaddleOCR returns: [[[box, (text, confidence)], ...], ...]
    """
    ok, msg = ocr_available()
    if not ok:
        raise RuntimeError(msg)

    import numpy as np
    from PIL import Image

    # Load image via PIL → numpy array (PaddleOCR expects numpy)
    img   = Image.open(io.BytesIO(raw))

    # Convert to RGB (PaddleOCR needs 3-channel)
    if img.mode != "RGB":
        img = img.convert("RGB")

    # Resize large images — cap at 2000px for speed
    w, h     = img.size
    max_side = max(w, h)
    if max_side > 2000:
        scale = 2000 / max_side
        img   = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    img_array = np.array(img)

    ocr    = _get_paddle()
    result = ocr.ocr(img_array, cls=True)

    # Flatten results into plain text
    lines = []
    if result and result[0]:
        for line in result[0]:
            if line and len(line) >= 2:
                text_info = line[1]
                if text_info and len(text_info) >= 1:
                    text       = text_info[0]
                    confidence = text_info[1] if len(text_info) > 1 else 1.0
                    # Only include text with confidence > 0.5
                    if confidence > 0.5 and text.strip():
                        lines.append(text.strip())

    return "\n".join(lines)


# ── DeepSeek structuring ───────────────────────────────────────────────────────

def _structure_text_with_deepseek(text: str) -> dict:
    if not cfg.deepseek_api_key:
        raise RuntimeError("DEEPSEEK_API_KEY required to structure OCR text.")
    payload = {
        "model":    cfg.deepseek_model,
        "messages": [
            {"role": "system",  "content": _BILL_JSON_PROMPT},
            {"role": "user",    "content": f"Extract bill data from this OCR text:\n\n{text}"},
        ],
        "temperature": 0.0,
        "max_tokens":  2048,
    }
    resp = requests.post(
        f"{cfg.deepseek_api_base.rstrip('/')}/chat/completions",
        headers={
            "Authorization": f"Bearer {cfg.deepseek_api_key}",
            "Content-Type":  "application/json",
        },
        json=payload,
        timeout=(15, cfg.bill_structure_timeout),
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    return _parse_json_response(content)


# ── Main entry point ───────────────────────────────────────────────────────────

def extract_bill_from_image(image_b64: str, mime: str = "image/jpeg",
                            filename: str = "bill.jpg") -> dict:
    """
    Extract structured bill data from an image using PaddleOCR + DeepSeek.
    Returns dict with bill fields + image_id for attachment.
    """
    raw      = base64.b64decode(image_b64)
    image_id = uuid.uuid4().hex[:12]
    store_image(image_id, filename, image_b64, mime)

    try:
        ocr_text = _ocr_bytes(raw)
        if not ocr_text.strip():
            return {
                "error": (
                    "No text found in image. Use a clearer, well-lit photo of the bill "
                    "(avoid blur and shadows)."
                ),
                "image_id": image_id,
            }
        _log.info("PaddleOCR extracted %d chars from %s", len(ocr_text), filename)
        data              = _structure_text_with_deepseek(ocr_text)
        data["ocr_preview"] = ocr_text[:500] + ("…" if len(ocr_text) > 500 else "")
    except Exception as e:
        _log.warning("Bill extraction failed (paddle ocr): %s", e)
        return {"error": str(e), "image_id": image_id}

    data["image_id"]          = image_id
    data["extraction_method"] = "paddleocr"
    data["filename"]          = filename
    return data
