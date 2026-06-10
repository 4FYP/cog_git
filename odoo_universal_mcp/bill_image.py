"""
Bill / invoice image extraction for vendor bill creation in Odoo.

Pipeline (Option B — free, no vision API):
  1. Tesseract OCR (pytesseract) on preprocessed image
  2. DeepSeek structures OCR text into bill JSON
"""
import base64
import io
import json
import logging
import re
import shutil
import uuid

import requests

from .config import cfg

_log = logging.getLogger(__name__)

_IMAGE_STORE: dict[str, dict] = {}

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


def store_image(image_id: str, filename: str, b64: str, mime: str):
    _IMAGE_STORE[image_id] = {
        "filename": filename,
        "b64": b64,
        "mime": mime or "image/jpeg",
    }


def get_image(image_id: str) -> dict | None:
    return _IMAGE_STORE.get(image_id)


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
    # e.g. "import this bill in odoo"
    if "import" in msg and ("odoo" in msg or "bill" in msg):
        return True
    return False


def format_bill_extracted(data: dict) -> str:
    """Formatted read-only summary — no Odoo record created."""
    lines = data.get("lines") or []
    rows = []
    for i, ln in enumerate(lines, 1):
        desc = ln.get("description") or ln.get("name") or "—"
        qty = ln.get("quantity", 1)
        price = ln.get("unit_price") or ln.get("amount") or 0
        amt = ln.get("amount") or (float(qty) * float(price))
        rows.append(f"| {i} | {desc} | {qty} | {price} | {amt} |")

    table = (
        "| # | Description | Qty | Unit Price | Amount |\n"
        "|---|-------------|-----|------------|--------|\n" + "\n".join(rows)
        if rows else "_No line items detected._"
    )
    currency = data.get("currency") or ""
    total = data.get("total_amount", "")
    total_s = f"{currency} {total}".strip() if total != "" else "—"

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


def ocr_available() -> tuple[bool, str]:
    """Return (ok, message) for OCR readiness."""
    try:
        from PIL import Image  # noqa: F401
        import pytesseract
    except ImportError:
        return False, "Run: pip install pillow pytesseract"
    if not shutil.which("tesseract"):
        return False, "Run: sudo apt install tesseract-ocr"
    try:
        pytesseract.get_tesseract_version()
        return True, "ok"
    except Exception as e:
        return False, f"Tesseract error: {e}"


def _parse_json_response(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{[\s\S]*\}", text)
        if m:
            return json.loads(m.group(0))
        raise


def _preprocess_for_ocr(img):
    """Improve OCR accuracy on phone photos of bills."""
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps

    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    # Upscale small images; cap size so OCR stays fast on production servers
    w, h = img.size
    max_side = max(w, h)
    if max_side > 2000:
        scale = 2000 / max_side
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)
        w, h = img.size
    min_side = min(w, h)
    if min_side < 900:
        scale = 900 / min_side
        img = img.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)

    gray = ImageOps.grayscale(img)
    gray = ImageEnhance.Contrast(gray).enhance(1.8)
    gray = ImageEnhance.Sharpness(gray).enhance(1.5)
    gray = gray.filter(ImageFilter.MedianFilter(size=3))
    return gray


def _ocr_bytes(raw: bytes) -> str:
    ok, msg = ocr_available()
    if not ok:
        raise RuntimeError(msg)

    from PIL import Image
    import pytesseract

    img = Image.open(io.BytesIO(raw))
    processed = _preprocess_for_ocr(img)

    # Single fast pass (multiple PSM modes caused 30s+ gunicorn worker timeouts)
    text = pytesseract.image_to_string(processed, config="--psm 6 -l eng")
    text = (text or "").strip()
    if not text:
        text = pytesseract.image_to_string(processed, config="--psm 4 -l eng").strip()
    return text


def _structure_text_with_deepseek(text: str) -> dict:
    if not cfg.deepseek_api_key:
        raise RuntimeError("DEEPSEEK_API_KEY required to structure OCR text.")
    payload = {
        "model": cfg.deepseek_model,
        "messages": [
            {"role": "system", "content": _BILL_JSON_PROMPT},
            {"role": "user", "content": f"Extract bill data from this OCR text:\n\n{text}"},
        ],
        "temperature": 0.0,
        "max_tokens": 2048,
    }
    resp = requests.post(
        f"{cfg.deepseek_api_base.rstrip('/')}/chat/completions",
        headers={
            "Authorization": f"Bearer {cfg.deepseek_api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=(15, cfg.bill_structure_timeout),
    )
    resp.raise_for_status()
    content = resp.json()["choices"][0]["message"]["content"]
    return _parse_json_response(content)


def extract_bill_from_image(image_b64: str, mime: str = "image/jpeg",
                            filename: str = "bill.jpg") -> dict:
    """
    Extract structured bill data from an image using OCR + DeepSeek.
    Returns dict with bill fields + image_id for attachment.
    """
    raw = base64.b64decode(image_b64)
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
        _log.info("Bill OCR extracted %d chars from %s", len(ocr_text), filename)
        data = _structure_text_with_deepseek(ocr_text)
        data["ocr_preview"] = ocr_text[:500] + ("…" if len(ocr_text) > 500 else "")
    except Exception as e:
        _log.warning("Bill extraction failed (ocr): %s", e)
        return {"error": str(e), "image_id": image_id}

    data["image_id"] = image_id
    data["extraction_method"] = "ocr"
    data["filename"] = filename
    return data
