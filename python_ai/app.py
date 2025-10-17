"""Flask API to draft Gmail replies and quotation PDFs for Dexterous.

Key features
- Parses free-text inquiries into line items (profiles, brackets, end caps, etc.)
- Maps prices from prices_normalized.json and HSN/Part No./PER from hsn_mapping.json
- GSTIN gate: won't create a formal PDF until a valid GSTIN is present
- Creates Gmail drafts (reply in-thread) and applies the label "Draft prepared" (configurable)
- Endpoint to remove the label after you send the email from Gmail
- Lightweight thread checker to detect new customer replies since our last draft
"""

from __future__ import annotations

import base64
import io
import json
import os
import queue
import re
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from flask import Flask, Response, jsonify, request

# PDF
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

# Gmail
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

# Optional OpenAI (polish / FAQ)
try:
    from openai import OpenAI
except Exception:
    OpenAI = None


# -------------------------
# CONFIG / PATHS
# -------------------------
BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "generated_quotes"
CATALOGS_DIR = BASE_DIR / "catalogs"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
CATALOGS_DIR.mkdir(parents=True, exist_ok=True)

# Prefer uploaded copies; fallback to local
PRICES_PATH = Path(os.getenv("PRICES_PATH", "/mnt/data/prices_normalized.json"))
HSN_MAP_PATH = Path(os.getenv("HSN_MAP_PATH", "/mnt/data/hsn_mapping.json"))

# Robust logo discovery
LOGO_PATH = Path(os.getenv("LOGO_PATH", "/mnt/data/company_logo.png"))
if not LOGO_PATH.exists():
    LOGO_PATH = BASE_DIR / "company_logo.png"

# Robust catalog discovery
CATALOG_PATH = Path(os.getenv("CATALOG_PATH", "/mnt/data/aluminium_profile_catalog.pdf"))
if not CATALOG_PATH.exists():
    for p in [BASE_DIR / "aluminium_profile_catalog.pdf", CATALOGS_DIR / "aluminium_profile_catalog.pdf"]:
        if p.exists():
            CATALOG_PATH = p
            break

# Security / Labels
API_KEY = os.getenv("QUOTE_API_KEY", "Marketing@123")
DRAFT_LABEL_NAME = os.getenv("DRAFT_LABEL_NAME", "Draft prepared")  # <- final label text

# GST
GST_RATE = float(os.getenv("GST_RATE", "18"))

# Gmail / From
FROM_ADDR = os.getenv("FROM_ADDR", "marketing@dexterousaluminiumprofile.com")
GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.compose",
]
GMAIL_TOKEN = os.getenv("GMAIL_TOKEN_JSON", str(BASE_DIR / "google_oauth" / "token.json"))

# Attach catalog on info replies
ATTACH_CATALOG_ALWAYS = True

# OpenAI (optional)
OPENAI_API_KEY = (os.getenv("OPENAI_API_KEY", "") or "").strip()
AI_MODEL = os.getenv("AI_MODEL", "gpt-4o-mini")

# Company / Bank / Terms
COMPANY = {
    "name": "DEXTEROUS AUTOMATION APT",
    "address_lines": [
        "Opp. Continental Automotive, No. 51B, 50-A, Bommasandra Industrial Area",
        "Bommasandra–Jigani Link Road, Bengaluru – 560099",
        "Phone: +91 87222 72222 | +91 96635 28179",
        "Email: marketing@dexterousaluminiumprofile.com",
        "GSTIN: 29CSMPS2537N1ZT",
    ],
}
BANK = {
    "account_name": "Dexterous (Automation Apt)",
    "bank_name": "ICICI Bank A/C",
    "account_no": "316905000753",
    "ifsc": "ICIC0003169",
    "branch": "Bommasandra",
}
TERMS_DECLARATION = [
    "Quotation valid for 24 hours from date/time of issue.",
    "100% advance payment is required.",
    "Transportation at buyer's scope.",
    "Transit damage is not covered unless insured.",
    "Lead time: 1–2 days from techno-commercial clearance.",
    "Goods once sold will not be taken back or exchanged.",
    "Profile trimming: Both ends may be trimmed ~10 mm to remove anodizing burn marks.",
]

# App state
app = Flask(__name__)
events: "queue.Queue[Dict[str, str]]" = queue.Queue()
THREAD_STATE: Dict[str, Dict[str, Any]] = {}


# -------------------------
# UTIL / AUTH
# -------------------------
def _ok_key() -> bool:
    key = request.headers.get("x-api-key") or request.args.get("api_key")
    return key == API_KEY


def push_event(kind: str, msg: str) -> None:
    events.put({"type": kind, "message": msg, "time": datetime.now().strftime("%H:%M:%S")})


def gmail_service():
    """Initialise Gmail API service client from token file or JSON string."""
    try:
        token_path = Path(GMAIL_TOKEN)
        if token_path.exists():
            creds = Credentials.from_authorized_user_file(str(token_path), scopes=GMAIL_SCOPES)
        else:
            creds = Credentials.from_authorized_user_info(json.loads(GMAIL_TOKEN), scopes=GMAIL_SCOPES)
        return build("gmail", "v1", credentials=creds)
    except Exception as exc:
        push_event("ERROR", f"Gmail auth/init failed: {exc}")
        raise


def _b64(message: MIMEMultipart) -> str:
    return base64.urlsafe_b64encode(message.as_bytes()).decode()


# -------------------------
# DATA LOADERS
# -------------------------
def load_prices() -> List[Dict[str, Any]]:
    path = PRICES_PATH if PRICES_PATH.exists() else (BASE_DIR / "prices_normalized.json")
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        push_event("WARN", f"Prices file load failed: {exc}")
        return []


def load_hsn_map() -> Dict[str, Dict[str, str]]:
    path = HSN_MAP_PATH if HSN_MAP_PATH.exists() else (BASE_DIR / "hsn_mapping.json")
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        push_event("WARN", f"HSN map load failed: {exc}")
        return {}

    # normalize shapes (dict or list accepted)
    if isinstance(raw, dict):
        out: Dict[str, Dict[str, str]] = {}
        for key, value in raw.items():
            key_text = str(key or "").strip()
            if not key_text or not isinstance(value, dict):
                continue
            hsn = value.get("HSN / SAC") or value.get("HSN") or ""
            part = value.get("PART No.") or value.get("Part No.") or value.get("PART") or ""
            per = value.get("PER") or value.get("Unit") or value.get("per") or ""
            out[key_text] = {"HSN / SAC": str(hsn), "PART No.": str(part), "PER": str(per)}
        return out

    if isinstance(raw, list):
        out: Dict[str, Dict[str, str]] = {}
        for row in raw:
            if not isinstance(row, dict):
                continue
            key_text = (
                row.get("Description of Goods")
                or row.get("Description")
                or row.get("desc")
                or row.get("Name")
                or ""
            )
            key_text = str(key_text).strip()
            if not key_text:
                continue
            hsn = row.get("HSN / SAC") or row.get("HSN") or row.get("HSN-SAC") or ""
            part = row.get("PART No.") or row.get("Part No.") or row.get("PART") or row.get("PART_NO") or ""
            per = row.get("PER") or row.get("Unit") or row.get("per") or ""
            out[key_text] = {"HSN / SAC": str(hsn), "PART No.": str(part), "PER": str(per)}
        return out

    push_event("WARN", f"HSN map has unexpected type: {type(raw)}")
    return {}


PRICES = load_prices()


def _flatten_prices(prices: Any) -> List[Dict[str, Any]]:
    if isinstance(prices, list):
        return list(prices)
    out: List[Dict[str, Any]] = []
    if isinstance(prices, dict):
        for key, value in prices.items():
            if isinstance(value, list):
                for row in value:
                    rec = dict(row)
                    rec["_group"] = key
                    out.append(rec)
            elif isinstance(value, dict):
                rec = dict(value)
                rec["_group"] = key
                out.append(rec)
    return out


PRICE_ROWS = _flatten_prices(PRICES)
HSN_MAP = load_hsn_map()


def _norm(text: str) -> str:
    cleaned = (text or "").lower().replace("×", "x")
    return re.sub(r"[^a-z0-9x]+", "", cleaned)


_HSN_INDEX: Dict[str, Dict[str, str]] = {}
for key, value in HSN_MAP.items():
    norm_key = _norm(key)
    if norm_key:
        _HSN_INDEX[norm_key] = value


# -------------------------
# LABEL HELPERS
# -------------------------
def ensure_label(service, name: str) -> str:
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    for lb in labels:
        if lb.get("name") == name:
            return lb["id"]
    created = service.users().labels().create(
        userId="me",
        body={
            "name": name,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        },
    ).execute()
    return created["id"]


def modify_message_labels(service, message_id: str, add: Optional[List[str]] = None, remove: Optional[List[str]] = None):
    body = {"addLabelIds": add or [], "removeLabelIds": remove or []}
    return service.users().messages().modify(userId="me", id=message_id, body=body).execute()


# -------------------------
# GSTIN
# -------------------------
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$", re.I)


def has_valid_gstin(text: Optional[str]) -> bool:
    if not text:
        return False
    return bool(GSTIN_RE.match(str(text).strip()))


# -------------------------
# PARSING / MATCHING
# -------------------------
def normalize(text: str) -> str:
    cleaned = (text or "").lower().replace("×", "x")
    cleaned = re.sub(r"[^a-z0-9\sx\.-]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_items_free_text(text: str) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for raw in re.split(r"[;\n]+", text or ""):
        line = normalize(raw)
        if not line:
            continue

        # basic product family guess
        name: Optional[str] = None
        if "cover profile" in line and "slot 8" in line:
            name = "Cover Profile Slot 8"
        elif "t-nut" in line or "t nut" in line or "slot nut" in line:
            name = "T-Nut"
        elif "end cap" in line or "endcap" in line:
            name = "End Cap"
        elif "bracket" in line:
            name = "Bracket"
        elif "profile" in line:
            name = "Profile"
        if not name:
            continue

        size = ""
        msize = re.search(r"(\d{1,3}\s*x\s*\d{1,3}(\s*x\s*\d{1,3})?)", line)
        if msize:
            size = msize.group(1).replace(" ", "")

        quantity: Optional[float] = None
        mqty = re.search(r"(qty|quantity|nos?|pcs?)\s*[:=]?\s*(\d+(\.\d+)?)", line)
        if mqty:
            quantity = float(mqty.group(2))
        else:
            m2 = re.search(r"(\d+)\s*(nos?|pcs?|pieces?)\b", line)
            if m2:
                quantity = float(m2.group(1))

        unit: Optional[str] = None
        if any(tok in line for tok in ["meter", "metre", "mtr", "mtrs", "mtrs.", "m"]):
            unit = "Meter"
        elif re.search(r"\b(nos?|pcs?)\b", line):
            unit = "Nos"

        items.append({"product_name": name, "size": size, "quantity": quantity, "unit": unit})
    return items


def classify_family(name: str) -> str:
    norm_name = normalize(name)
    if "bracket" in norm_name:
        return "BRACKET"
    if "cover profile" in norm_name:
        return "PROFILE"
    if "profile" in norm_name:
        return "PROFILE"
    if "end cap" in norm_name:
        return "ENDCAP"
    if "t-nut" in norm_name:
        return "T-NUT"
    return "ITEM"


SCHEMA = {
    "BRACKET": ["size", "quantity", "unit"],
    "PROFILE": ["size", "quantity", "unit"],
    "ENDCAP": ["size", "quantity", "unit"],
    "T-NUT": ["size", "quantity", "unit"],
    "ITEM": ["quantity", "unit"],
}


def missing_fields(item: Dict[str, Any]) -> List[str]:
    family = classify_family(item.get("product_name") or item.get("description") or "")
    required = SCHEMA.get(family, ["quantity", "unit"])
    missing: List[str] = []
    for field in required:
        value = item.get("quantity") if field == "quantity" else item.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(field)
    return missing


def best_price_match(name: str) -> Dict[str, Any]:
    target_tokens = set(normalize(name).split())
    best_row: Optional[Dict[str, Any]] = None
    best_score = -1
    for row in PRICE_ROWS:
        candidate_tokens = set(
            normalize(row.get("product_name") or row.get("name") or row.get("_group", "")).split()
        )
        score = len(target_tokens & candidate_tokens)
        if score > best_score:
            best_row = row
            best_score = score
    return best_row or {}


def _lookup_hsn_part_from_price_row(row: Dict[str, Any]) -> Tuple[str, str, str]:
    if not row:
        return "", "", ""
    hsn = row.get("hsn") or row.get("HSN / SAC") or ""
    part = row.get("part_no") or row.get("PART No.") or ""
    per = row.get("per") or row.get("PER") or row.get("unit") or ""
    return str(hsn), str(part), str(per)


def hsn_part_variants(name: str, size: str) -> List[str]:
    base = (name or "").strip()
    variants = [base]
    if size:
        variants.insert(0, f"{base} {size}".strip())
    return variants


def lookup_hsn_part(name: str, size: str) -> Tuple[str, str, str]:
    # Prefer explicit map first
    if HSN_MAP:
        for candidate in hsn_part_variants(name, size):
            match = HSN_MAP.get(candidate) or HSN_MAP.get(candidate.strip())
            if match:
                return (
                    match.get("HSN / SAC", "") or "",
                    match.get("PART No.", "") or "",
                    match.get("PER", "") or "",
                )
            alt = _HSN_INDEX.get(_norm(candidate))
            if alt:
                return (
                    alt.get("HSN / SAC", "") or "",
                    alt.get("PART No.", "") or "",
                    alt.get("PER", "") or "",
                )
        name_tokens = set(normalize((name or "") + " " + (size or "")).split())
        best_key: Optional[str] = None
        best_hits = -1
        for key, value in HSN_MAP.items():
            key_tokens = set(normalize(key).split())
            hits = len(name_tokens & key_tokens)
            if hits > best_hits:
                best_key = key
                best_hits = hits
        if best_key and best_hits > 0:
            match = HSN_MAP[best_key]
            return (
                match.get("HSN / SAC", "") or "",
                match.get("PART No.", "") or "",
                match.get("PER", "") or "",
            )

    # Fallback to price row hints
    price_row = best_price_match(name)
    return _lookup_hsn_part_from_price_row(price_row)


def build_items(items_in: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    built: List[Dict[str, Any]] = []
    for raw in items_in:
        name = raw.get("product_name") or raw.get("name") or "Item"
        size = (raw.get("size") or "").replace("×", "x").replace(" ", "")
        qty_raw = raw.get("quantity") if raw.get("quantity") not in (None, "") else raw.get("qty")
        quantity = float(qty_raw) if qty_raw not in (None, "") else None
        unit = raw.get("unit") if raw.get("unit") not in (None, "") else None

        price_row = best_price_match(name)
        try:
            rate = float(
                price_row.get("rate")
                or price_row.get("Rate")
                or price_row.get("price")
                or price_row.get("Price")
                or 0
            )
        except Exception:
            rate = 0.0

        hsn, part_no, per = lookup_hsn_part(name, size)
        per_display = (per or unit or "").title() if (per or unit) else ""
        amount = rate * quantity if quantity is not None else 0.0

        built.append(
            {
                "product_name": name,
                "description": f"{name}{(' ' + size) if size else ''}".strip(),
                "size": size,
                "qty": quantity,
                "unit": unit,
                "rate": rate,
                "amount": amount,
                "hsn": hsn or "—",
                "part_no": part_no or "—",
                "per": per_display or "—",
            }
        )
    return built


def all_complete(items: List[Dict[str, Any]]) -> bool:
    for item in items:
        if missing_fields(
            {
                "product_name": item.get("product_name"),
                "size": item.get("size"),
                "quantity": item.get("qty"),
                "unit": item.get("unit"),
            }
        ):
            return False
    return True


# -------------------------
# QUOTE PDF
# -------------------------
def inr_words(value: float) -> str:
    ones = [
        "",
        "One",
        "Two",
        "Three",
        "Four",
        "Five",
        "Six",
        "Seven",
        "Eight",
        "Nine",
        "Ten",
        "Eleven",
        "Twelve",
        "Thirteen",
        "Fourteen",
        "Fifteen",
        "Sixteen",
        "Seventeen",
        "Eighteen",
        "Nineteen",
    ]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]
    number = int(round(value))
    if number == 0:
        return "Zero"

    def two(num: int) -> str:
        return ones[num] if num < 20 else tens[num // 10] + ("" if num % 10 == 0 else " " + ones[num % 10])

    def three(num: int) -> str:
        result = ""
        if num >= 100:
            result += ones[num // 100] + " Hundred"
            num %= 100
            if num:
                result += " and "
        if num:
            result += two(num)
        return result

    out = ""
    crore = number // 10000000
    number %= 10000000
    lakh = number // 100000
    number %= 100000
    thousand = number // 1000
    number %= 1000
    remainder = number
    if crore:
        out += three(crore) + " Crore "
    if lakh:
        out += three(lakh) + " Lakh "
    if thousand:
        out += three(thousand) + " Thousand "
    if remainder:
        out += three(remainder)
    return out.strip()


def new_quote_no() -> str:
    return f"DQA-{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:4].upper()}"


def make_pdf(quote_no: str, buyer: Dict[str, Any], items: List[Dict[str, Any]], out_path: Path) -> None:
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="Tiny", fontSize=8, leading=10))
    styles.add(ParagraphStyle(name="Small", fontSize=9, leading=12))
    styles.add(ParagraphStyle(name="H2", fontSize=11, leading=14, spaceAfter=4, textColor=colors.HexColor("#333333")))

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )
    story: List[Any] = []

    img = Image(str(LOGO_PATH), width=36 * mm, height=36 * mm) if LOGO_PATH and Path(LOGO_PATH).exists() else None
    comp_lines = ["<b>" + COMPANY["name"] + "</b>"] + COMPANY["address_lines"]
    if img:
        header_data = [[img, Paragraph("<br/>".join(comp_lines), styles["Small"])]]
    else:
        header_data = [
            [
                Paragraph(comp_lines[0], styles["H2"]),
                Paragraph("<br/>".join(comp_lines[1:]), styles["Small"]),
            ]
        ]
    header_tbl = Table(header_data, colWidths=[45 * mm, 130 * mm])
    header_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story.append(header_tbl)
    story.append(Spacer(1, 6))

    qdate = datetime.now().strftime("%d-%b-%Y")
    meta_tbl = Table(
        [["Quotation No.", quote_no, "Dated", qdate]],
        colWidths=[30 * mm, 65 * mm, 25 * mm, 55 * mm],
    )
    meta_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
            ]
        )
    )
    story.append(meta_tbl)
    story.append(Spacer(1, 6))

    def addr_panel(title: str, data: Dict[str, Any]) -> Table:
        rows = [
            [Paragraph(f"<b>{title}</b>", styles["Small"]), ""],
            ["Name", f"{data.get('name', '')} — {data.get('company', '')}"],
            ["Address", data.get("address", "")],
            ["GSTIN/UIN", data.get("gstin", "") or data.get("gstin_uin", "")],
            ["State Name / Code", data.get("state", "")],
            ["Contact", data.get("phone", "")],
            ["E-Mail", data.get("email", "")],
        ]
        panel = Table(rows, colWidths=[40 * mm, 60 * mm])
        panel.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                    ("FONTSIZE", (0, 0), (-1, -1), 8),
                ]
            )
        )
        return panel

    consignee = buyer.get("consignee") or buyer
    story.append(
        Table(
            [[addr_panel("Consignee (Ship to)", consignee), addr_panel("Buyer (Bill to)", buyer)]],
            colWidths=[100 * mm, 80 * mm],
        )
    )
    story.append(Spacer(1, 8))

    # Items table
    table_data = [
        ["Sl", "Description of Goods", "HSN/SAC", "Part No.", "Due on", "Quantity", "Rate", "Per", "Amount"]
    ]
    subtotal = 0.0
    today_str = qdate
    for idx, item in enumerate(items, 1):
        subtotal += float(item["amount"])
        qty_val = item["qty"]
        qty_str = "" if qty_val is None else (f"{int(qty_val)}" if float(qty_val).is_integer() else f"{qty_val}")
        table_data.append(
            [
                str(idx),
                item["description"],
                item["hsn"],
                item["part_no"],
                today_str,
                qty_str,
                f"{float(item['rate']):.2f}",
                item["per"],
                f"{float(item['amount']):.2f}",
            ]
        )
    gst_val = subtotal * (GST_RATE / 100.0)
    grand = subtotal + gst_val

    table_data.append(["", "", "", "", "", "", "Subtotal", "", f"{subtotal:.2f}"])
    table_data.append(["", "", "", "", "", "", f"IGST@{int(GST_RATE)}%", "", f"{gst_val:.2f}"])
    table_data.append(["", "", "", "", "", "", "Grand Total", "", f"{grand:.2f}"])

    tbl = Table(
        table_data,
        colWidths=[10 * mm, 58 * mm, 18 * mm, 20 * mm, 18 * mm, 18 * mm, 18 * mm, 14 * mm, 24 * mm],
    )
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#efefef")),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (-4, 1), (-1, -1), "RIGHT"),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 6))

    story.append(Paragraph(f"Amount Chargeable (in words): <b>{inr_words(grand)} Only</b>", styles["Small"]))
    story.append(Spacer(1, 6))

    story.append(Paragraph("<b>Declaration</b>", styles["H2"]))
    story.append(Paragraph("• " + "<br/>• ".join(TERMS_DECLARATION), styles["Tiny"]))
    story.append(Spacer(1, 4))

    story.append(Paragraph("<b>Company's Bank Details</b>", styles["H2"]))
    bank_rows = [
        ["A/c Holder's Name", BANK["account_name"]],
        ["Bank Name", BANK["bank_name"]],
        ["A/c No.", BANK["account_no"]],
        ["Branch & IFS Code", f"{BANK['branch']} & {BANK['ifsc']}"],
    ]
    bank_tbl = Table(bank_rows, colWidths=[45 * mm, 125 * mm])
    bank_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("BACKGROUND", (0, 0), (-1, 0), colors.whitesmoke),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(bank_tbl)
    story.append(Spacer(1, 8))
    story.append(Paragraph("This is a Computer Generated Document", styles["Tiny"]))

    doc.build(story)
    with open(out_path, "wb") as handle:
        handle.write(buffer.getvalue())


# -------------------------
# AI HELPERS (optional)
# -------------------------
def _openai_client():
    if not OPENAI_API_KEY or OpenAI is None:
        return None
    try:
        return OpenAI(api_key=OPENAI_API_KEY)
    except Exception as exc:
        push_event("WARN", f"OpenAI init failed: {exc}")
        return None


def ai_polish(text: str) -> str:
    client = _openai_client()
    if not client:
        return text
    try:
        system = (
            "You are a polite B2B sales assistant for Dexterous Aluminium Profile. "
            "Keep replies concise, Indian business formal, and customer-friendly. "
            "Do not invent prices or commitments. Preserve any item lines and rupee amounts."
        )
        response = client.chat.completions.create(
            model=AI_MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": f"Polish the email below without changing facts:\n\n{text}"},
            ],
            temperature=0.2,
        )
        return (response.choices[0].message.content or "").strip() or text
    except Exception as exc:
        push_event("WARN", f"OpenAI polish failed: {exc}")
        return text


def ai_faq_answer(original_message: str) -> Optional[str]:
    client = _openai_client()
    if not client:
        return None
    try:
        system = (
            "You are a sales engineer at Dexterous Aluminium Profile. "
            "Answer the customer's question briefly (4-7 lines max). "
            "Reference typical bracket/profile variations (e.g., 20x20, 30x30, 40x40; slot 6/8; L/T/Corner brackets), "
            "typical materials (6063-T5/T6, anodized), typical lead time (1–2 days from clearance), "
            "GST 18% general note, and that freight is extra. "
            "Do NOT give prices. Avoid over-committing. "
            "End with a clear list of info we need to issue a quotation: size, quantity & unit (Nos/Meter), company name, GSTIN, address, phone."
        )
        user_prompt = (
            "Customer email:\n\"\"\"\n"
            + original_message
            + "\n\"\"\"\nWrite a concise reply as plain text."
        )
        response = client.chat.completions.create(
            model=AI_MODEL, messages=[{"role": "system", "content": system}, {"role": "user", "content": user_prompt}],
            temperature=0.3,
        )
        return (response.choices[0].message.content or "").strip()
    except Exception as exc:
        push_event("WARN", f"OpenAI FAQ answer failed: {exc}")
        return None


# ---------- NEW: decorate replies with subject + catalog line ----------
def decorate_reply(body_text: str, subject: str, always_note: bool = True) -> str:
    """Prefix reply with a mini title from the original subject and append a catalog note."""
    subj = (subject or "").strip()
    title = f"RE: {subj}" if subj else "RE: Your enquiry"
    note  = "\n\nCatalog attached for your reference." if always_note else ""
    return f"{title}\n\n{body_text.rstrip()}{note}\n"


def compose_ai_reply(
    buyer: Dict[str, Any],
    subject: str,
    original_message: str,
    built_items: List[Dict[str, Any]],
) -> Tuple[str, bool]:
    name = buyer.get("name") or "Customer"
    greeting = f"Dear {name},"
    msg_low = (original_message or "").lower()

    family_words = ["bracket", "profile", "end cap", "endcap", "connector", "cover profile", "t-nut", "slot nut"]
    mentions_family = any(word in msg_low for word in family_words)
    mentions_sizes = bool(re.search(r"\b\d{1,3}\s*x\s*\d{1,3}\b", msg_low))
    mentions_qty = bool(re.search(r"\b(qty|quantity|nos?|pcs?)\b", msg_low))
    wants_price = bool(re.search(r"\b(price|rate|cost|quote|quotation|qtn)\b", msg_low))

    # Catalog/discovery question without size/qty
    if not built_items and mentions_family and not (mentions_sizes or mentions_qty or wants_price):
        prod_word = next(
            (word for word in ["bracket", "profile", "end cap", "connector", "cover profile", "t-nut"] if word in msg_low),
            "product",
        )
        body = (
            f"{greeting}\n\n"
            f"We have several types of {prod_word.title()}s (e.g., 20×20, 30×30, 40×40, 45×45).\n"
            "Please share exact size and quantity with unit (Nos/Meter). "
            "For a formal quotation, kindly share your Name, Company, Address, GSTIN and Phone number.\n\n"
            "Regards,\nTeam Dexterous\n"
        )
        body = decorate_reply(ai_polish(body), subject, always_note=True)
        return body, True  # force catalog attached

    # FAQ-style question
    if not built_items and (
        "?" in msg_low
        or any(
            msg_low.startswith(prefix)
            for prefix in ["what", "how", "which", "do you", "can you", "is it", "are you", "lead time", "gst"]
        )
    ):
        faq_answer = ai_faq_answer(original_message)
        if faq_answer:
            faq_answer += "\n\nFor the quotation, kindly share your Name, Company, Address, GSTIN and Phone number."
            body = decorate_reply(ai_polish(f"{greeting}\n\n{faq_answer}\n\nRegards,\nTeam Dexterous\n"), subject, True)
            return body, True

    # Generic checklist
    if not built_items:
        body = (
            f"{greeting}\n\n"
            "Thank you for contacting Dexterous Aluminium Profile.\n\n"
            "To prepare an accurate quote, please confirm:\n"
            "• Product sizes (e.g., 20×20, 30×60) and required lengths (in meters)\n"
            "• Quantity per size and unit (Nos or Meter)\n"
            "• Accessories needed (end caps, brackets, connectors, cover profiles, fasteners)\n"
            "• Delivery location & GSTIN (for tax and freight)\n\n"
            "Also share your Name, Company, Address, GSTIN and Phone number.\n\n"
            "Regards,\nTeam Dexterous\n"
        )
        body = decorate_reply(ai_polish(body), subject, True)
        return body, True

    # Items exist → summary + asks
    lines: List[str] = []
    subtotal = 0.0
    have_prices = False
    for item in built_items[:12]:
        desc = item["description"]
        unit = item.get("unit") or (item.get("per") if item.get("per") not in (None, "—") else None)
        qty = item.get("qty")
        rate = item.get("rate") or 0.0
        missing: List[str] = []
        if qty is None:
            missing.append("qty")
        if unit is None or unit == "—":
            missing.append("unit (Nos or Meter)")
        if qty is not None and rate:
            amount = float(qty) * float(rate)
            subtotal += amount
            have_prices = True
            lines.append(f"- {desc} — {qty} {unit or ''} × ₹{rate:.2f}{('/' + unit) if unit else ''} ≈ ₹{amount:,.2f}")
        else:
            if rate:
                have_prices = True
                missing_text = ", ".join(missing) if missing else "details"
                lines.append(f"- {desc} — ₹{rate:.2f}{('/' + (unit or '')) if unit else ''} (please confirm {missing_text})")
            else:
                missing_text = ", ".join(missing) if missing else "details"
                lines.append(f"- {desc} (please confirm {missing_text})")

    note = ""
    if have_prices and subtotal > 0:
        note = (
            f"\nIndicative subtotal (before GST & freight): ₹{subtotal:,.2f}\n"
            f"GST: {int(GST_RATE)}% extra. Freight at actuals.\n"
        )

    next_step = (
        "Please confirm sizes, lengths in meters, and any accessories required. "
        "For the quotation, also share your Name, Company, Address, GSTIN and Phone number. "
        "If you’d like a formal PDF quotation, reply 'QUOTE' and we’ll send a draft in this thread."
    )
    body = f"{greeting}\n\nThanks for your enquiry. Summary:\n" + "\n".join(lines) + f"\n{note}\n{next_step}\n\nRegards,\nTeam Dexterous\n"
    body = decorate_reply(ai_polish(body), subject, True)
    return body, True


def build_clarification_body(buyer_name: str, items: List[Dict[str, Any]], buyer: Dict[str, Any]) -> str:
    lines: List[str] = []
    for idx, item in enumerate(items, 1):
        missing = missing_fields(
            {
                "product_name": item.get("product_name"),
                "size": item.get("size"),
                "quantity": item.get("qty"),
                "unit": item.get("unit"),
            }
        )
        if missing:
            title = item.get("product_name") or item.get("description") or f"Item {idx}"
            questions: List[str] = []
            if "size" in missing:
                questions.append("size (e.g., 30x30, 40x40)")
            if "quantity" in missing:
                questions.append("quantity")
            if "unit" in missing:
                questions.append("unit (Nos or Meter)")
            lines.append(f"• {title} — please confirm {', '.join(questions)}.")
    if not (buyer.get("address") or "").strip():
        lines.append("• Full bill-to/ship-to address.")
    if not (buyer.get("state") or "").strip():
        lines.append("• State Name/Code for GST.")
    if not (buyer.get("gstin") or "").strip():
        lines.append("• GSTIN (15 characters).")
    if not (buyer.get("phone") or "").strip():
        lines.append("• Contact phone number.")

    intro = f"Hello {buyer_name or 'Sir/Madam'},\n\nThanks for your enquiry. To prepare an accurate quotation, please help with:"
    outro = "\n\nOnce we have these details, we’ll share the formal quotation (PDF) here.\n\nRegards,\nDEXTEROUS AUTOMATION APT – Sales"
    message = intro + ("\n" + "\n".join(lines) if lines else "\n• Kindly confirm items with qty & unit, and your address details.") + outro
    return ai_polish(message)


def build_quote_body(buyer_name: Optional[str], quote_no: str) -> str:
    return ai_polish(
        f"Dear {buyer_name or 'Customer'},\n\n"
        f"Please find attached Quotation {quote_no}.\n\n"
        "Regards,\nDEXTEROUS AUTOMATION APT – Sales"
    )


# -------------------------
# DRAFT CREATION
# -------------------------
def create_gmail_draft_reply(
    service,
    *,
    to_email: str,
    subject: str,
    body_text: str,
    attachments: Optional[List[Tuple[str, bytes]]] = None,
    thread_id: Optional[str] = None,
    in_reply_to: Optional[str] = None,
):
    mail = MIMEMultipart()
    if to_email:
        mail["To"] = to_email
    mail["From"] = FROM_ADDR
    mail["Subject"] = subject
    if in_reply_to:
        mail["In-Reply-To"] = in_reply_to
        mail["References"] = in_reply_to
    mail.attach(MIMEText(body_text, "plain", "utf-8"))
    for filename, payload in attachments or []:
        subtype = "pdf" if filename.lower().endswith(".pdf") else "octet-stream"
        part = MIMEApplication(payload, _subtype=subtype)
        part.add_header("Content-Disposition", "attachment", filename=filename)
        mail.attach(part)
    body = {"message": {"raw": _b64(mail)}}
    if thread_id:
        body["message"]["threadId"] = thread_id

    draft = service.users().drafts().create(userId="me", body=body).execute()

    # Label the underlying message of the draft
    try:
        message_id = (draft.get("message") or {}).get("id")
        if message_id:
            label_id = ensure_label(service, DRAFT_LABEL_NAME)
            modify_message_labels(service, message_id, add=[label_id])
    except Exception as exc:
        push_event("WARN", f"Could not label draft: {exc}")

    return draft


# -------------------------
# ROUTES
# -------------------------
@app.get("/health")
def health():
    return jsonify(ok=True)


@app.post("/gmail/incoming")
def gmail_incoming():
    if not _ok_key():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    try:
        data = request.get_json(force=True) or {}
        buyer = data.get("buyer") or {}
        to_addr = data.get("email") or buyer.get("email")
        subject = (data.get("subject") or "Quotation Request").strip()
        message = (data.get("message") or "").strip()
        thread_id = (data.get("threadId") or "").strip() or None
        in_reply_to = (data.get("in_reply_to") or "").strip() or None

        # Merge items per thread (update qty/unit when repeated)
        state_key = thread_id or "NO_THREAD"
        seen = THREAD_STATE.get(state_key, {"items": []})
        parsed_now = extract_items_free_text(message)
        merged = seen["items"] + parsed_now
        unique: Dict[Tuple[Optional[str], Optional[str]], Dict[str, Any]] = {}
        for item in merged:
            key = (item.get("product_name"), item.get("size"))
            if key in unique:
                old = unique[key]
                if item.get("quantity") not in (None, ""):
                    old["quantity"] = item["quantity"]
                if item.get("unit") not in (None, ""):
                    old["unit"] = item["unit"]
            else:
                unique[key] = item
        merged_items = list(unique.values())
        THREAD_STATE[state_key] = {"items": merged_items}

        built = build_items(merged_items)
        complete = all_complete(built)

        service = gmail_service()
        attachments: List[Tuple[str, bytes]] = []
        if ATTACH_CATALOG_ALWAYS and CATALOG_PATH and CATALOG_PATH.exists():
            attachments.append((CATALOG_PATH.name, CATALOG_PATH.read_bytes()))

        # GSTIN gate: require valid GSTIN before generating a formal quotation
        gst_ok = has_valid_gstin((buyer.get("gstin") or buyer.get("gstin_uin") or "").strip())

        if not complete or not built or not gst_ok:
            if not gst_ok:
                name_for_msg = buyer.get("name") or "Customer"
                clar_body = build_clarification_body(name_for_msg, built, buyer)
                clar_body = clar_body.replace(
                    "To prepare an accurate quotation, please help with:",
                    "To prepare an accurate quotation, please help with:\n• Valid GSTIN/UIN (15 characters, e.g., 29ABCDE1234F1Z5)",
                )
                # Title + catalog line for GST path
                body_text = decorate_reply(ai_polish(clar_body), subject, True)
                attach_flag = True
            else:
                body_text, attach_flag = compose_ai_reply(buyer, subject, message, built)

            attach_list = attachments if (attach_flag and CATALOG_PATH and CATALOG_PATH.exists()) else []
            draft = create_gmail_draft_reply(
                service,
                to_email=to_addr,
                subject=f"Re: {subject}",
                body_text=body_text,
                attachments=attach_list,
                thread_id=thread_id,
                in_reply_to=in_reply_to,
            )
            THREAD_STATE[state_key]["last_draft_ts"] = datetime.now(timezone.utc).isoformat()
            push_event("DRAFT_CREATED", f"Clarification/Info draft {draft['id']} created")
            return jsonify(
                {
                    "ok": True,
                    "status": "AI_REPLY_DRAFTED",
                    "draft_id": draft["id"],
                    "threadId": (draft.get("message", {}) or {}).get("threadId"),
                }
            )

        # All good → build the quotation PDF
        quote_no = new_quote_no()
        out_pdf = OUTPUT_DIR / f"quotation_{quote_no}.pdf"
        make_pdf(quote_no, buyer, built, out_pdf)
        attachments.insert(0, (out_pdf.name, out_pdf.read_bytes()))
        body = build_quote_body(buyer.get("name"), quote_no)
        draft = create_gmail_draft_reply(
            service,
            to_email=to_addr,
            subject=f"Re: {subject}",
            body_text=body,
            attachments=attachments,
            thread_id=thread_id,
            in_reply_to=in_reply_to,
        )
        THREAD_STATE[state_key]["last_draft_ts"] = datetime.now(timezone.utc).isoformat()
        push_event("DRAFT_CREATED", f"Quotation draft {draft['id']} created")
        return jsonify(
            {
                "ok": True,
                "status": "QUOTATION_DRAFTED",
                "quote_no": quote_no,
                "draft_id": draft["id"],
                "threadId": (draft.get("message", {}) or {}).get("threadId"),
            }
        )
    except Exception as exc:
        push_event("ERROR", f"/gmail/incoming failed: {exc}")
        return jsonify({"ok": False, "error": str(exc), "trace": traceback.format_exc()}), 500


@app.post("/generate_pdf")
def generate_pdf():
    if not _ok_key():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    data = request.get_json(force=True) or {}
    buyer = data.get("buyer") or {}
    items = build_items(data.get("items") or [])
    quote_no = new_quote_no()
    out_pdf = OUTPUT_DIR / f"quotation_{quote_no}.pdf"
    make_pdf(quote_no, buyer, items, out_pdf)
    return jsonify({"ok": True, "quote_no": quote_no, "pdf_path": str(out_pdf)})


@app.post("/gmail/after_send/remove_draft_label")
def after_send_remove_label():
    """Call this after the draft has been SENT to remove the 'Draft prepared' label.

    POST JSON:
      { "message_id": "<sent_message_id>" }
      or
      { "threadId": "<thread_id>" }  # removes from all messages in the thread that still have it
    """
    if not _ok_key():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    data = request.get_json(force=True) or {}
    message_id = (data.get("message_id") or "").strip()
    thread_id = (data.get("threadId") or "").strip()
    if not message_id and not thread_id:
        return jsonify({"ok": False, "error": "Provide message_id or threadId"}), 400

    service = gmail_service()
    label_id = ensure_label(service, DRAFT_LABEL_NAME)

    removed = []
    try:
        if message_id:
            modify_message_labels(service, message_id, remove=[label_id])
            removed.append(message_id)
        else:
            # remove label from every message in the thread
            thr = service.users().threads().get(userId="me", id=thread_id, format="minimal").execute()
            for m in thr.get("messages", []):
                mid = m.get("id")
                labs = m.get("labelIds", [])
                if mid and labs and label_id in labs:
                    modify_message_labels(service, mid, remove=[label_id])
                    removed.append(mid)
    except Exception as exc:
        push_event("ERROR", f"after_send_remove_label failed: {exc}")
        return jsonify({"ok": False, "error": str(exc)}), 500

    return jsonify({"ok": True, "removed_from": removed})


@app.get("/gmail/check_thread")
def check_thread():
    """Poll to see if customer has replied AFTER our last draft.

    Query params:
      ?threadId=...
    Returns:
      has_new_customer_reply: bool
      replies: brief list of recent customer messages
    """
    if not _ok_key():
        return jsonify({"ok": False, "error": "Unauthorized"}), 401
    thread_id = (request.args.get("threadId") or "").strip()
    if not thread_id:
        return jsonify({"ok": False, "error": "threadId required"}), 400

    service = gmail_service()
    thr = service.users().threads().get(userId="me", id=thread_id, format="metadata").execute()
    last_state = THREAD_STATE.get(thread_id) or {}
    last_draft_ts = last_state.get("last_draft_ts")
    last_draft_dt = datetime.min.replace(tzinfo=timezone.utc)
    if last_draft_ts:
        try:
            # Accept either aware or naive-UTC isoformat
            last_draft_dt = datetime.fromisoformat(last_draft_ts.replace("Z", "+00:00"))
        except Exception:
            pass

    customer_replies = []
    for msg in thr.get("messages", []):
        headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
        from_header = headers.get("from", "")
        internal_date_ms = int(msg.get("internalDate", "0"))
        msg_dt = datetime.fromtimestamp(internal_date_ms / 1000.0, tz=timezone.utc)

        if msg_dt > last_draft_dt and FROM_ADDR.lower() not in from_header.lower():
            customer_replies.append(
                {"id": msg.get("id"), "snippet": msg.get("snippet", ""), "date": msg_dt.isoformat().replace("+00:00", "Z")}
            )

    return jsonify(
        {"ok": True, "threadId": thread_id, "has_new_customer_reply": len(customer_replies) > 0, "replies": customer_replies[:5]}
    )


@app.get("/events")
def sse():
    def stream():
        yield f"data: {json.dumps({'type': 'CONNECTED', 'message': 'ready'})}\n\n"
        while True:
            event = events.get()
            yield f"data: {json.dumps(event)}\n\n"

    return Response(stream(), mimetype="text/event-stream")


# -------------------------
# MAIN
# -------------------------
if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "5000"))
    app.run(host=host, port=port, debug=True)
