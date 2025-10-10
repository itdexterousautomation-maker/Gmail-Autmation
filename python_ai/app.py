# app.py - Tally-integrated Quotation API (drop-in)
# Save/overwrite and run: python app.py

import os
import re
import json
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from datetime import datetime
from flask import Flask, request, jsonify, send_from_directory, abort
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from email.message import EmailMessage
from email.utils import formataddr
import smtplib
from num2words import num2words

# Tally / XML
import requests
import xml.etree.ElementTree as ET
from typing import Optional

# Optional OpenAI
try:
    import openai
    OPENAI_AVAILABLE = True
except Exception:
    OPENAI_AVAILABLE = False

# ---------------- CONFIG ----------------
BASE = Path.cwd()
PORT = int(os.environ.get("PORT", 5000))
QUOTE_API_KEY = os.environ.get("QUOTE_API_KEY", "Marketing@123")

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", 587))
SMTP_USER = os.environ.get("SMTP_USER", "marketing@dexterousaluminiumprofile.com")
SMTP_PASS = os.environ.get("SMTP_PASS", "dckzyiuswzzgdbpp")
FROM_NAME = os.environ.get("FROM_NAME", "Dexterous Automation Apt")
FROM_ADDR = SMTP_USER
SMTP_SEND_DISABLED = os.environ.get("SMTP_SEND_DISABLED", "False").lower() in ("1", "true", "yes")

PRICES_FILE = BASE / "prices_normalized.json"
HSN_FILE = BASE / "hsn_mapping.json"
OUTPUT_DIR = BASE / "generated_quotes"
CATALOGS_DIR = BASE / "catalogs"
ASSETS_DIR = BASE / "assets"
LOGO_PATH_WINDOWS = r"C:\Dexterous_GmailAutomation\company_logo.png"
OUTPUT_DIR.mkdir(exist_ok=True)
ASSETS_DIR.mkdir(exist_ok=True)
CATALOGS_DIR.mkdir(exist_ok=True)

# Tally config (env)
TALLY_HOST = os.environ.get("TALLY_HOST", "http://127.0.0.1:9000")  # include http://
TALLY_COMPANY = os.environ.get("TALLY_COMPANY", "Dexterous(Automation APT)")  # optional exact company name to scope request
TALLY_TIMEOUT = float(os.environ.get("TALLY_TIMEOUT", 6.0))

COMPANY = {
    "name": os.environ.get("COMPANY_NAME", "Dexterous Automation Apt"),
    "addr1": os.environ.get("COMPANY_ADDR1", "Opp. Continental Automotive, No. 51B, 50-A, Bommasandra Industrial Area"),
    "addr2": os.environ.get("COMPANY_ADDR2", "Bommasandra–Jigani Link Road, Bengaluru – 560099"),
    "phone": os.environ.get("COMPANY_PHONE", "+91 87222 72222 | +91 96635 28179"),
    "email": FROM_ADDR,
    "gst": os.environ.get("COMPANY_GST", "29CSMPS2537N1ZT")
}

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
if OPENAI_API_KEY and OPENAI_AVAILABLE:
    openai.api_key = OPENAI_API_KEY

app = Flask(__name__)

# ---------- Utilities ----------
def money(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

def norm(s):
    if s is None:
        return ""
    return re.sub(r"\s+", " ", str(s).strip().lower())

def load_json_file(p: Path):
    try:
        if p.exists():
            raw = p.read_text(encoding="utf-8")
            if not raw.strip():
                return None
            return json.loads(raw)
    except Exception:
        pass
    return None

# ---------- Load price + HSN data ----------
PRICE_LIST = load_json_file(PRICES_FILE) or []
HSN_SRC = load_json_file(HSN_FILE) or {}

PRICE_MAP = {}
UNIT_MAP = {}
PRODUCT_INDEX = []

for rec in PRICE_LIST:
    if not rec or not isinstance(rec, dict):
        continue
    pname = str(rec.get("product_name") or rec.get("PRODUCT") or rec.get("product") or "").strip()
    size = str(rec.get("size") or rec.get("SIZE") or rec.get("size_text") or "").strip()
    price_val = rec.get("price") if rec.get("price") is not None else rec.get("PRICE", 0)
    unit = rec.get("unit") or rec.get("Unit") or rec.get("unit_of_measure") or ""
    category = rec.get("category") or rec.get("PRODUCT") or ""
    hsn = rec.get("hsn") or rec.get("HSN") or None
    partno = rec.get("partno") or rec.get("Part No") or None
    try:
        price_val = float(str(price_val).replace("Rs.", "").replace("/mtr", "").strip() or 0.0)
    except Exception:
        price_val = 0.0
    entry = {
        "product_name": pname,
        "size": size,
        "norm_name": norm(pname),
        "norm_size": norm(size),
        "price": price_val,
        "unit": unit,
        "category": (category or "").strip(),
        "hsn": hsn,
        "partno": partno
    }
    toks = [t for t in re.split(r'[\s\-/,_]+', entry["norm_name"]) if t]
    phrases = set()
    for i in range(len(toks)):
        for j in range(i, min(i+3, len(toks))):
            p = " ".join(toks[i:j+1]).strip()
            if p:
                phrases.add(p)
    entry["tokens"] = sorted(phrases, key=lambda x: -len(x))
    PRODUCT_INDEX.append(entry)
    key = f"{entry['norm_name']}::{entry['norm_size']}" if entry['norm_name'] or entry['norm_size'] else ""
    if key:
        PRICE_MAP[key] = entry["price"]
        UNIT_MAP[key] = entry["unit"]
    if entry['norm_name']:
        PRICE_MAP.setdefault(entry['norm_name'], entry["price"])
        UNIT_MAP.setdefault(entry['norm_name'], entry["unit"])
    if entry['norm_size']:
        PRICE_MAP.setdefault(entry['norm_size'], entry["price"])
        UNIT_MAP.setdefault(entry['norm_size'], entry["unit"])

# --- HSN loader + expansion (create normalized variants) ---
def _norm_key_variants(s):
    if not s:
        return []
    s0 = str(s)
    s1 = s0.replace('\u2013', '-').replace('\u2014', '-').replace('–', '-').replace('\xa0', ' ')
    s1 = re.sub(r'[\s]+', ' ', s1).strip().lower()
    variants = set([s1])
    if s1.startswith("profile "):
        variants.add(s1[len("profile "):].strip())
    compact = re.sub(r'[^a-z0-9]', '', s1)
    if compact:
        variants.add(compact)
    variants.add(re.sub(r'\s*x\s*', 'x', s1))
    if not s1.startswith("profile "):
        variants.add("profile " + s1)
    return list(variants)

HSN_MAP = {}
if isinstance(HSN_SRC, dict):
    for k, v in HSN_SRC.items():
        if k is None:
            continue
        entry = v if isinstance(v, dict) else {"hsn": v}
        for kk in _norm_key_variants(k):
            HSN_MAP[kk] = entry
else:
    for rec in (HSN_SRC or []):
        if not rec or not isinstance(rec, dict):
            continue
        desc = rec.get("Description of Goods") or rec.get("description") or rec.get("product_name") or rec.get("product") or rec.get("desc") or ""
        entry = {}
        if rec.get("HSN / SAC") or rec.get("hsn") or rec.get("HSN"):
            entry["hsn"] = rec.get("HSN / SAC") or rec.get("hsn") or rec.get("HSN")
        if rec.get("PART No.") or rec.get("partno") or rec.get("part_no") or rec.get("Part No"):
            entry["partno"] = rec.get("PART No.") or rec.get("partno") or rec.get("part_no") or rec.get("Part No")
        per = rec.get("PER") or rec.get("Per") or rec.get("per") or rec.get("unit") or ""
        if per:
            p = str(per).strip().lower()
            if "meter" in p or p.startswith("m"):
                entry["per"] = "Mtr"
            elif any(x in p for x in ("nos", "no", "piece", "pc")):
                entry["per"] = "Nos"
            else:
                entry["per"] = per
        for kk in _norm_key_variants(desc):
            HSN_MAP[kk] = entry

def lookup_hsn_part(entry, orig_line=None):
    hsn = entry.get("hsn") or ""
    partno = entry.get("partno") or ""
    per = ""
    keys_to_try = []
    if orig_line:
        keys_to_try.append(norm(orig_line))
    if entry.get("norm_name") and entry.get("norm_size"):
        keys_to_try += [f"{entry['norm_name']} {entry['norm_size']}", f"{entry['norm_name']}::{entry['norm_size']}"]
    keys_to_try += [entry.get("norm_name"), entry.get("norm_size")]
    for k in keys_to_try:
        if not k:
            continue
        kk = norm(k)
        if kk in HSN_MAP:
            v = HSN_MAP[kk]
            if isinstance(v, dict):
                if not hsn and v.get("hsn"):
                    hsn = v.get("hsn")
                if not partno and v.get("partno"):
                    partno = v.get("partno")
                if not per and v.get("per"):
                    per = v.get("per")
            elif isinstance(v, str):
                if not hsn:
                    hsn = v
    # substring fallback
    if (not hsn or not partno or not per) and entry.get("norm_name"):
        for hk, hv in HSN_MAP.items():
            if hk and hk in entry["norm_name"]:
                if isinstance(hv, dict):
                    hsn = hsn or hv.get("hsn","")
                    partno = partno or hv.get("partno","")
                    per = per or hv.get("per","")
                else:
                    hsn = hsn or str(hv)
    return {"hsn": (str(hsn) if hsn is not None else ""), "partno": (str(partno) if partno is not None else ""), "per": (per or "")}

# ---------- Matching ----------
SIZE_RE = re.compile(r'\b(\d{1,3}x\d{1,3}(?:\s*R(?:adius|)?|R\b)?)\b', re.I)

def parse_candidate_lines(text):
    lines = []
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s:
            continue
        # ignore buyer detail lines
        if re.search(r'\b(phone|gstin|gst|email|address|state|company|name|contact|mobile)\b', s, re.I):
            continue
        if s.startswith(('-', '*', '•')) or 'qty' in s.lower() or SIZE_RE.search(s) or re.search(r'\b\d+\b', s):
            s = re.sub(r'^[\-\*\u2022]\s*', '', s)
            lines.append(s.strip())
    return lines

def score_entry_for_line(entry, ln_norm, size_token):
    score = 0
    if entry['norm_name'] and entry['norm_name'] in ln_norm:
        score += 20
    token_count = sum(1 for tok in entry.get('tokens',[]) if tok and re.search(r'\b' + re.escape(tok) + r'\b', ln_norm))
    score += token_count * 3
    if entry['norm_size'] and size_token:
        ns = entry['norm_size']
        st = norm(size_token)
        if ns == st or st in ns or ns in st:
            score += 15
    if 'end cap' in ln_norm and ('end cap' in entry.get('norm_name','') or 'end cap' in entry.get('category','').lower()):
        score += 8
    if 'profile' in ln_norm and ('profile' in entry.get('norm_name','') or 'profile' in entry.get('category','').lower()):
        score += 8
    if 'end cap' in ln_norm and 'profile' in entry.get('norm_name',''):
        score -= 40
    if 'profile' in ln_norm and 'end cap' in entry.get('norm_name',''):
        score -= 40
    score += len(entry.get('norm_name','')) / 50.0
    return score

def find_requested_items(text):
    text = text or ""
    lines = parse_candidate_lines(text)
    found = []
    not_matched = []
    for ln in lines:
        ln_norm = norm(ln)
        qty = None
        mqty = re.search(r'(?:qty[:\s\-]*|quantity[:\s\-]*|\bx\s*)(\d{1,5})\b', ln, re.I)
        if mqty:
            try:
                qty = int(mqty.group(1))
            except:
                qty = None
        if qty is None:
            mlast = re.search(r'\b(\d{1,5})\b(?!.*\d)', ln)
            if mlast and not re.search(r'\d+x\d+', ln):
                try:
                    qty = int(mlast.group(1))
                except:
                    qty = None
        msize = SIZE_RE.search(ln)
        size_token = msize.group(1).strip() if msize else ""
        candidates = []
        for entry in PRODUCT_INDEX:
            score = score_entry_for_line(entry, ln_norm, size_token)
            if score > 0:
                candidates.append((score, entry))
        if candidates:
            candidates.sort(key=lambda x: (-x[0], x[1].get('norm_name','')))
            best = candidates[0][1]
            found_qty = qty if qty is not None else None
            found.append({"item": best, "qty": found_qty, "orig_line": ln})
        else:
            not_matched.append({"line": ln, "qty": qty, "size": size_token})
    # dedupe
    uniq = []
    seen = set()
    for r in found:
        key = (r["item"]["norm_name"], r["item"]["norm_size"], r.get("orig_line",""))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(r)
    return uniq, not_matched

# ---------- Unit detection ----------
def detect_unit(entry):
    u = (entry.get("unit") or "").lower()
    name = (entry.get("norm_name") or "") + " " + (entry.get("category") or "")
    if u and any(x in u for x in ("m", "meter", "mtr")):
        return "Mtr"
    if u and any(x in u for x in ("no", "nos", "pc", "pcs", "piece")):
        return "Nos"
    if re.search(r'\b(profile|cover profile|cover)\b', name, re.I):
        return "Mtr"
    return "Nos"

# ---------- Tally Integration (HTTP/XML) ----------
def _build_tally_single_item_request(name: str):
    # Request that filters StockItem by exact NAME to reduce payload.
    # This XML is tolerant — if TALLY_COMPANY is set we include it.
    company_tag = f"<SVCURRENTCOMPANY>{TALLY_COMPANY}</SVCURRENTCOMPANY>" if TALLY_COMPANY else ""
    # The REPORTNAME "List of StockItems" returns stock items; filter using <STATICVARIABLES><SVCURRENTCOMPANY> optionally.
    # Many Tally versions accept a FETCH of STOCKITEM and a <FILTER> by NAME, but to keep compatibility we request list and then match.
    xml = f"""<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>EXPORT</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>List of StockItems</REPORTNAME>
        <STATICVARIABLES>
          {company_tag}
          <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
        <TALLYMESSAGE>
          <STOCKITEM NAME="{name}"></STOCKITEM>
        </TALLYMESSAGE>
      </REQUESTDATA>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>"""
    return xml

def _build_tally_fullstock_request():
    company_tag = f"<SVCURRENTCOMPANY>{TALLY_COMPANY}</SVCURRENTCOMPANY>" if TALLY_COMPANY else ""
    xml = f"""<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>EXPORT</TALLYREQUEST>
  </HEADER>
  <BODY>
    <EXPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>List of StockItems</REPORTNAME>
        <STATICVARIABLES>
          {company_tag}
          <SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>
        </STATICVARIABLES>
      </REQUESTDESC>
    </EXPORTDATA>
  </BODY>
</ENVELOPE>"""
    return xml

def _parse_numeric_text(txt: str) -> Optional[float]:
    if not txt:
        return None
    try:
        cleaned = "".join(ch for ch in str(txt) if ch.isdigit() or ch in ".,-")
        cleaned = cleaned.replace(",", "")
        if cleaned == "":
            return None
        return float(cleaned)
    except Exception:
        return None

def fetch_price_from_tally(product: str, size: str) -> Optional[float]:
    """
    Try to fetch price from Tally:
      1) First try a targeted request using the combined name
      2) If not found, fetch full stock list (heavier) and search
    Returns float price if found, else None.
    """
    if not TALLY_HOST:
        return None
    # Construct likely item name variants
    try:
        candidates = []
        combined = (product + " " + size).strip()
        if combined:
            candidates.append(combined)
        if product:
            candidates.append(product)
        # normalized variants remove extra spaces
        candidates = [c for c in candidates if c]
        headers = {"Content-Type": "application/xml"}
        # 1) Try targeted request for each candidate
        for cand in candidates:
            try:
                req_xml = _build_tally_single_item_request(cand)
                resp = requests.post(TALLY_HOST, data=req_xml.encode("utf-8"), headers=headers, timeout=TALLY_TIMEOUT)
                if resp.status_code != 200:
                    continue
                root = ET.fromstring(resp.content)
                # Search for STOCKITEM nodes
                for node in root.findall(".//STOCKITEM"):
                    # name detection
                    name_node = node.find(".//NAME") or node.find(".//STOCKITEMNAME") or node.find(".//NAME.LIST")
                    name_text = name_node.text.strip() if (name_node is not None and name_node.text) else ""
                    if name_text and (cand.lower() in name_text.lower() or name_text.lower() in cand.lower()):
                        # try common numeric tags
                        for tag in ("RATE", "PURCHASERATE", "CLOSINGRATE", "LASTPURCHASERATE", "SALEPRICE"):
                            t = node.find(f".//{tag}")
                            if t is not None and t.text:
                                val = _parse_numeric_text(t.text)
                                if val and val > 0:
                                    return val
                        # fallback: scan children for first numeric
                        for ch in node.iter():
                            if ch is not None and ch.text:
                                val = _parse_numeric_text(ch.text)
                                if val and 0 < val < 1e8:
                                    return val
                # no STOCKITEM nodes or not matched; continue to next cand
            except Exception:
                # skip to next candidate
                continue

        # 2) Full export fallback (heavier)
        try:
            req_xml = _build_tally_fullstock_request()
            resp = requests.post(TALLY_HOST, data=req_xml.encode("utf-8"), headers=headers, timeout=TALLY_TIMEOUT)
            if resp.status_code != 200:
                return None
            root = ET.fromstring(resp.content)
            # Gather all STOCKITEM nodes
            for node in root.findall(".//STOCKITEM"):
                # find name
                name_node = node.find(".//NAME") or node.find(".//STOCKITEMNAME")
                name_text = name_node.text.strip() if (name_node is not None and name_node.text) else ""
                # match heuristics
                match_target = (product + " " + size).strip().lower()
                if not match_target:
                    match_target = product.strip().lower()
                if not name_text:
                    continue
                nlow = name_text.lower()
                if (match_target and (match_target in nlow or nlow in match_target)) or (product.strip().lower() in nlow):
                    # try common numeric tags
                    for tag in ("RATE", "PURCHASERATE", "CLOSINGRATE", "LASTPURCHASERATE", "SALEPRICE"):
                        t = node.find(f".//{tag}")
                        if t is not None and t.text:
                            val = _parse_numeric_text(t.text)
                            if val and val > 0:
                                return val
                    # fallback numeric search
                    for ch in node.iter():
                        if ch is not None and ch.text:
                            val = _parse_numeric_text(ch.text)
                            if val and 0 < val < 1e8:
                                return val
            # if reach here nothing found
            return None
        except Exception:
            return None
    except Exception:
        return None

def get_price(product: str, size: str) -> float:
    """
    Primary: try Tally.
    Secondary: fall back to PRICE_MAP and PRICE_LIST.
    Returns float price (0.0 if not found).
    """
    try:
        tally_price = fetch_price_from_tally(product or "", size or "")
        if tally_price is not None:
            return float(tally_price)
    except Exception:
        pass

    # Fallback to loaded PRICE_MAP / PRODUCT_INDEX entries
    try:
        pnorm = norm(product or "")
        snorm = norm(size or "")
        key_candidates = [
            f"{pnorm}::{snorm}",
            f"{pnorm} {snorm}".strip(),
            pnorm,
            snorm
        ]
        for kc in key_candidates:
            if kc and kc in PRICE_MAP and PRICE_MAP[kc]:
                try:
                    return float(PRICE_MAP[kc])
                except:
                    continue
        # fallback: scan PRODUCT_INDEX for substring matches
        for entry in PRODUCT_INDEX:
            if pnorm and pnorm in (entry.get("norm_name") or ""):
                try:
                    v = float(entry.get("price") or 0.0)
                    if v:
                        return v
                except:
                    continue
            if snorm and snorm in (entry.get("norm_size") or ""):
                try:
                    v = float(entry.get("price") or 0.0)
                    if v:
                        return v
                except:
                    continue
    except Exception:
        pass
    return 0.0

# ---------- PDF generation ----------
def generate_quote_no():
    now = datetime.now()
    year = now.year
    if now.month < 4:
        fy = f"{year-1}-{str(year)[-2:]}"
    else:
        fy = f"{year}-{str(year+1)[-2:]}"
    counter_file = BASE / "quote_counter.json"
    data = {"last": 0}
    if counter_file.exists():
        try:
            data = json.loads(counter_file.read_text(encoding="utf-8"))
        except:
            data = {"last": 0}
    data["last"] = data.get("last", 0) + 1
    counter_file.write_text(json.dumps(data), encoding="utf-8")
    return f"DQA/{fy}/{data['last']:03d}"

def _fmt(n: Decimal):
    try:
        return "{:,.2f}".format(n)
    except Exception:
        return str(n)

def generate_quotation_pdf(buyer, matched_items, quote_no=None):
    if not quote_no:
        quote_no = generate_quote_no()
    filename = f"quotation_{quote_no.replace('/', '-')}.pdf"
    filepath = OUTPUT_DIR / filename

    doc = SimpleDocTemplate(str(filepath), pagesize=A4,
                            rightMargin=12*mm, leftMargin=12*mm,
                            topMargin=12*mm, bottomMargin=12*mm)
    elements = []
    styles = getSampleStyleSheet()
    normal = styles["Normal"]; normal.fontSize = 9
    bold = ParagraphStyle("bold", parent=normal, fontName="Helvetica-Bold", fontSize=11)
    right = ParagraphStyle("right", parent=normal, alignment=TA_RIGHT)

    # Header
    logo_cell = None
    try:
        if Path(LOGO_PATH_WINDOWS).exists():
            img = Image(LOGO_PATH_WINDOWS)
            img.drawHeight = 20*mm
            ratio = float(img.imageWidth) / float(img.imageHeight) if img.imageHeight else 1.0
            img.drawWidth = 20*mm * ratio
            logo_cell = img
        else:
            alt = ASSETS_DIR / "logo.png"
            if alt.exists():
                img = Image(str(alt))
                img.drawHeight = 20*mm
                ratio = float(img.imageWidth) / float(img.imageHeight) if img.imageHeight else 1.0
                img.drawWidth = 20*mm * ratio
                logo_cell = img
    except Exception:
        logo_cell = None

    company_lines = [
        f"<b>{COMPANY['name']}</b>",
        COMPANY['addr1'],
        COMPANY['addr2'],
        COMPANY['phone'],
        COMPANY['email'],
        f"GSTIN: {COMPANY['gst']}"
    ]
    comp_para = Paragraph("<br/>".join(company_lines), normal)

    if logo_cell:
        header_table = Table([[logo_cell, comp_para]], colWidths=[30*mm, None])
    else:
        header_table = Table([[comp_para]], colWidths=[None])
    header_table.setStyle(TableStyle([("VALIGN", (0,0), (-1,-1), "MIDDLE"), ("LEFTPADDING",(1,0),(1,0),8)]))
    elements.append(header_table)
    elements.append(Spacer(1,6))

    # Meta
    meta_left = Paragraph("", normal)
    meta_right_html = f"<b>Quotation No.</b> {quote_no}<br/><b>Dated</b> {datetime.now().strftime('%d-%b-%Y')}"
    meta_right = Paragraph(meta_right_html, right)
    meta_table = Table([[meta_left, meta_right]], colWidths=[110*mm, 70*mm])
    meta_table.setStyle(TableStyle([("FONTNAME",(0,0),(-1,-1),"Helvetica"),("FONTSIZE",(0,0),(-1,-1),9)]))
    elements.append(meta_table)
    elements.append(Spacer(1,6))

    # Buyer blocks
    def block(prefix, b):
        lines = [f"<b>{prefix}</b>"]
        if b.get("name"): lines.append(b.get("name"))
        if b.get("company"): lines.append(b.get("company"))
        if b.get("address"): lines.append(b.get("address"))
        if b.get("gstin"): lines.append("GSTIN: " + b.get("gstin"))
        if b.get("state"): lines.append("State: " + b.get("state"))
        if b.get("phone"): lines.append("Phone: " + b.get("phone"))
        if b.get("email"): lines.append("Email: " + b.get("email"))
        return Paragraph("<br/>".join(lines), normal)

    consignee = block("Consignee (Ship to)", buyer)
    billto = block("Buyer (Bill to)", buyer)
    cb = Table([[consignee, billto]], colWidths=[85*mm, 85*mm])
    cb.setStyle(TableStyle([("VALIGN",(0,0),(-1,-1),"TOP")]))
    elements.append(cb)
    elements.append(Spacer(1,8))

    # Table
    header = ["SI.no", "Description of Goods", "HSN/SAC", "Part No", "Due on", "Quantity", "Rate", "Per", "Amount"]
    table_data = [header]
    subtotal = Decimal("0.00")
    today = datetime.now().strftime("%d-%b-%Y")

    for i, rec in enumerate(matched_items, start=1):
        ent = rec["item"]
        qty = Decimal(str(rec.get("qty") or 0))
        desc_text = rec.get("orig_line") or ((ent.get("product_name") or "") + ((" - " + (ent.get("size") or "")) if ent.get("size") else ""))
        desc_para = Paragraph(str(desc_text), normal)

        # rate lookup using Tally first, fallback to PRICE_MAP/entry
        product_name_for_lookup = ent.get("product_name") or ent.get("norm_name") or ""
        size_for_lookup = ent.get("size") or ent.get("norm_size") or ""
        rate_val = get_price(product_name_for_lookup, size_for_lookup)
        rate = money(rate_val or ent.get("price") or 0.0)
        amount = money(rate * qty)
        subtotal += amount

        hp = lookup_hsn_part(ent, orig_line=desc_text)
        hsn = hp.get("hsn") or ent.get("hsn") or ""
        partno = hp.get("partno") or ent.get("partno") or ""
        per_unit = hp.get("per") or detect_unit(ent)

        table_data.append([
            str(i),
            desc_para,
            str(hsn),
            str(partno),
            today,
            str(qty),
            _fmt(rate),
            per_unit,
            _fmt(amount)
        ])

    # spacer row
    table_data.append(["", "", "", "", "", "", "", "", ""])

    # totals (formatted with commas)
    gst = money(subtotal * Decimal("0.18"))
    grand = money(subtotal + gst)
    table_data.append(["", "", "", "", "", "", "", "Subtotal", _fmt(subtotal)])
    table_data.append(["", "", "", "", "", "", "", "GST @18%", _fmt(gst)])
    table_data.append(["", "", "", "", "", "", "", "Grand Total", _fmt(grand)])

    # Column widths (Amount extended)
    col_widths = [10*mm, 64*mm, 18*mm, 20*mm, 18*mm, 14*mm, 16*mm, 10*mm, 20*mm]

    table = Table(table_data, colWidths=col_widths, repeatRows=1)
    style = TableStyle([
        ("BACKGROUND",(0,0),(-1,0), colors.HexColor("#e6e6e6")),
        ("GRID", (0,0), (-1,-1), 0.35, colors.black),
        ("ALIGN", (0,0), (0,-1), "CENTER"),
        ("ALIGN", (5,1), (5,-1), "CENTER"),
        ("ALIGN", (6,1), (6,-1), "RIGHT"),
        ("ALIGN", (8,1), (8,-1), "RIGHT"),
        ("ALIGN", (1,1), (1,-1), "LEFT"),
        ("FONTSIZE",(0,0),(-1,-1),9),
        ("VALIGN",(0,0),(-1,-1),"MIDDLE"),
        ("LEFTPADDING",(1,0),(1,-1),4),
        ("RIGHTPADDING",(6,0),(8,-1),6),
    ])
    # bold totals rows
    total_rows_start = len(table_data) - 3
    total_rows_end = len(table_data) - 1
    style.add("FONTNAME", (0, total_rows_start), (-1, total_rows_end), "Helvetica-Bold")
    style.add("FONTSIZE", (7, total_rows_start), (8, total_rows_end), 10)
    table.setStyle(style)

    elements.append(table)
    elements.append(Spacer(1,8))

    # Amount in words
    try:
        grand_float = float(grand)
        rupees = int(grand_float)
        paise = int(round((grand_float - rupees) * 100))
        if paise:
            words = num2words(rupees, to="cardinal", lang="en_IN").title() + f" Rupees And {num2words(paise, to='cardinal', lang='en_IN').title()} Paise"
        else:
            words = num2words(rupees, to="cardinal", lang="en_IN").title()
    except Exception:
        words = num2words(int(grand), lang="en").title()
    elements.append(Paragraph(f"<b>Amount Chargeable (in words):</b> {words} Only", normal))
    elements.append(Spacer(1,6))

    # Terms & Bank details
    terms = [
        "1. Quotation: Valid for 24 hours from date/time of quotation.",
        "2. Terms of Payment: 100% advance payment is required.",
        "3. Transportation: Transportation costs will be your responsibility.",
        "4. Transit Insurance: We are not responsible for transit damage unless insured.",
        "5. Dispatch: Lead time 1-2 days from techno-commercial clearance. No return/exchange.",
        "6. Responsibility: Ceases if shortages/damages not reported within 24 hours.",
        "7. Profile Trimming: Both ends trimmed ~10mm if anodizing burn marks are found."
    ]
    elements.append(Paragraph("<b>Declaration / Terms & Conditions:</b>", bold))
    for t in terms:
        elements.append(Paragraph(t, normal))
    elements.append(Spacer(1,6))
    elements.append(Paragraph("<b>Company's Bank Details</b>", bold))
    elements.append(Paragraph("A/c Holder's Name : Dexterous (Automation Apt)", normal))
    elements.append(Paragraph("Bank Name : ICICI BANK A/C", normal))
    elements.append(Paragraph("A/c No : 316905000753", normal))
    elements.append(Paragraph("Branch & IFSC : Bommasandra & ICIC0003169", normal))
    elements.append(Spacer(1,12))
    elements.append(Paragraph("Authorised Signatory", ParagraphStyle("right", parent=normal, alignment=TA_RIGHT)))
    elements.append(Spacer(1,8))
    elements.append(Paragraph("This is a Computer Generated Document", ParagraphStyle("center", parent=normal, alignment=TA_CENTER)))

    doc.build(elements)
    return str(filepath), quote_no

# ---------- Email send ----------
def send_email_with_attachments(to_email, subject, body_text, attachments):
    if SMTP_SEND_DISABLED:
        print("SMTP disabled; would send to:", to_email, "subject:", subject)
        return True, "send_disabled"
    msg = EmailMessage()
    msg["From"] = formataddr((FROM_NAME, FROM_ADDR))
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body_text)
    for p in attachments:
        try:
            with open(p, "rb") as f:
                data = f.read()
                maintype = "application"
                subtype = "pdf" if str(p).lower().endswith(".pdf") else "octet-stream"
                msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=Path(p).name)
        except Exception as e:
            print("Attachment error:", e)
    try:
        server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30)
        server.starttls()
        if SMTP_USER and SMTP_PASS:
            server.login(SMTP_USER, SMTP_PASS)
        server.send_message(msg)
        server.quit()
        return True, ""
    except Exception as e:
        return False, str(e)

# ---------- OpenAI reply helper ----------
def ai_reply_text(buyer_name, item_lines, grand_total, need_details=False):
    if OPENAI_API_KEY and OPENAI_AVAILABLE:
        try:
            if need_details:
                prompt = f"Write a short polite sales email asking {buyer_name} for missing details (product size/qty or buyer GST/phone)."
            else:
                prompt = f"Write a short professional email to {buyer_name} attaching the quotation. List items:\n" + ("\n".join(item_lines)) + f"\nGrand Total: {grand_total} INR"
            resp = openai.ChatCompletion.create(model="gpt-4o-mini", messages=[{"role":"user","content":prompt}], max_tokens=250, temperature=0.2)
            return resp["choices"][0]["message"]["content"].strip()
        except Exception:
            pass
    if need_details:
        return (f"Hello {buyer_name or 'Customer'},\n\nWe need product size and/or quantity details to prepare the quotation. Please reply with size and qty (e.g. 'End Cap 30x30 qty 10').\n\nRegards,\nSales Team")
    else:
        body = f"Hello {buyer_name or 'Customer'},\n\nPlease find attached our quotation.\n\n"
        if item_lines:
            body += "\n".join(item_lines) + "\n\n"
        body += f"Grand Total (incl. GST): {grand_total} INR\n\nRegards,\nSales Team\nDexterous Automation Apt"
        return body

# ---------- API endpoint ----------
def check_api_key(req):
    return (req.headers.get("x-api-key") or "") == QUOTE_API_KEY

@app.route("/process_message", methods=["POST"])
def process_message():
    if not check_api_key(request):
        return jsonify({"error":"unauthorized"}), 401
    data = request.get_json(force=True) or {}
    buyer = data.get("buyer", {}) or {}
    email = (data.get("email") or buyer.get("email") or "").strip()
    subject = data.get("subject") or ""
    body = data.get("body") or data.get("message") or data.get("preview") or ""
    if not email:
        return jsonify({"error":"recipient email missing"}), 400

    raw_text = (subject + "\n\n" + body).strip()

    catalogs = []
    if CATALOGS_DIR.exists() and CATALOGS_DIR.is_dir():
        for f in sorted(CATALOGS_DIR.glob("*.pdf")):
            catalogs.append(str(f))

    # Is it a quote request?
    if not re.search(r'\b(quote|quotation|pricing|price|rate|send quotation|send quote|rates|qty|quantity)\b', raw_text, re.I):
        greeting = ai_reply_text(buyer.get("name","Customer"), [], "0.00", need_details=False)
        ok, err = send_email_with_attachments(email, "Dexterous Automation - Catalog", greeting, catalogs)
        return jsonify({"reply": greeting, "email_status": "sent" if ok else f"failed:{err}", "attachments": [Path(p).name for p in catalogs]})

    matches, not_matched = find_requested_items(raw_text)

    if not matches:
        ask = ai_reply_text(buyer.get("name","Customer"), [], "0.00", need_details=True)
        ok, err = send_email_with_attachments(email, "Dexterous Automation - Need item details", ask, catalogs)
        return jsonify({"reply": ask, "email_status": "sent" if ok else f"failed:{err}", "not_matched": not_matched})

    # Ensure buyer details present
    req_fields = ["name","phone","company","gstin","address","state"]
    missing = [f for f in req_fields if not buyer.get(f)]
    if missing:
        ask = ai_reply_text(buyer.get("name","Customer"), [], "0.00", need_details=True)
        ok, err = send_email_with_attachments(email, "Dexterous Automation - Missing buyer details", ask, catalogs)
        return jsonify({"reply": ask, "missing_fields": missing, "email_status": "sent" if ok else f"failed:{err}"})

    missing_qty = [m for m in matches if not m.get("qty")]
    if missing_qty:
        lines = [f"{m['orig_line'] if m.get('orig_line') else (m['item']['product_name']+' '+m['item']['size'])} - Qty missing" for m in missing_qty]
        ask = ("Hello {},\n\nWe need quantity for the following items to generate the quotation:\n".format(buyer.get("name","Customer"))
               + "\n".join(lines) + "\n\nPlease reply with quantities.")
        ok, err = send_email_with_attachments(email, "Dexterous Automation - Quantity required", ask, catalogs)
        return jsonify({"reply": ask, "missing_qty": lines, "email_status": "sent" if ok else f"failed:{err}"})

    # Generate PDF
    pdf_path, quote_no = generate_quotation_pdf(buyer, matches)

    item_lines = []
    subtotal = Decimal("0.00")
    for m in matches:
        ent = m["item"]
        qty = int(m["qty"] or 0)
        product_name_for_lookup = ent.get("product_name") or ent.get("norm_name") or ""
        size_for_lookup = ent.get("size") or ent.get("norm_size") or ""
        rate_val = get_price(product_name_for_lookup, size_for_lookup)
        rate = money(rate_val or ent.get("price") or 0)
        amt = money(rate * qty)
        subtotal += amt
        desc = m.get("orig_line") or (ent.get("product_name") or ent.get("norm_name") or "")
        item_lines.append(f"{desc} — Qty: {qty} — Rate: {_fmt(rate)} — Amount: {_fmt(amt)}")

    gst = money(subtotal * Decimal("0.18"))
    grand = money(subtotal + gst)
    reply = ai_reply_text(buyer.get("name","Customer"), item_lines, f"{_fmt(grand)}", need_details=False)
    subject_out = f"Quotation from Dexterous Automation - {quote_no}"
    final_attachments = [pdf_path] + catalogs
    ok, err = send_email_with_attachments(email, subject_out, reply, final_attachments)
    status = "sent" if ok else f"email_failed:{err}"

    return jsonify({
        "reply": reply,
        "attachments": [Path(x).name for x in final_attachments],
        "email_status": status,
        "quote_no": quote_no,
        "not_matched_lines": not_matched
    })

@app.route("/pdf/<path:filename>", methods=["GET"])
def serve_pdf(filename):
    path = OUTPUT_DIR / filename
    if not path.exists():
        abort(404)
    return send_from_directory(str(OUTPUT_DIR), filename, as_attachment=True)

if __name__ == "__main__":
    print("Quotation API starting on port", PORT)
    app.run(host="0.0.0.0", port=PORT, debug=True)
