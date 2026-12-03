"""
AP invoice processing engine.

Design rule, and the one thing to say out loud in the demo:
    THE MODEL EXTRACTS. PYTHON DECIDES.

The LLM is used for exactly one job -- turning an unstructured invoice into a
typed record. Every number after that (sums, tax checks, tolerance bands,
cumulative PO consumption) is computed in Python, and every decision comes
from an explicit rule with a named reason. A language model is never asked to
do arithmetic it can get subtly wrong, and never asked to approve a payment.

The pipeline is a generator. It yields one StageResult per stage so the UI can
render progress as it happens rather than after the fact.
"""
from __future__ import annotations

import os
import io
import json
import time
import sqlite3
import difflib
import datetime as dt
from dataclasses import dataclass, field, asdict
from typing import Any, Iterator

import pdfplumber

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "runs.db")
PO_CSV = os.path.join(HERE, "data", "po_master.csv")

# ---------------------------------------------------------------------------
# Policy. Every threshold here is a business decision, not a magic number.
# Keep them in one place so a process owner could read and change them.
# ---------------------------------------------------------------------------
POLICY = {
    # A vendor may overbill a PO by this fraction before a human is involved.
    # 2% absorbs freight rounding and FX drift without absorbing real overruns.
    "po_tolerance_pct": 0.02,
    # Rupee rounding slack when checking the invoice's own arithmetic.
    "arithmetic_slack_inr": 1.00,
    # Above this, a clean invoice still goes to a human. Automation ceiling,
    # not a correctness threshold -- it caps the blast radius of a bad extract.
    "auto_approve_ceiling_inr": 500000.00,
    # Vendor-name similarity below this is treated as a different vendor.
    "vendor_match_floor": 0.85,
    # Invoices extracted from an image are never auto-approved.
    "vision_requires_review": True,
}

STAGES = ["Ingest", "Extract", "Validate", "Match", "Decide", "Log"]


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------
@dataclass
class StageResult:
    stage: str
    ok: bool
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)
    ms: int = 0


@dataclass
class Decision:
    status: str          # APPROVE | HOLD | REJECT
    code: str            # machine-readable reason
    headline: str        # one line a non-technical buyer can act on
    reasons: list[str] = field(default_factory=list)
    assignee: str | None = None


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS runs (
            run_id         INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at     TEXT,
            source_file    TEXT,
            vendor         TEXT,
            invoice_number TEXT,
            invoice_date   TEXT,
            po_ref         TEXT,
            total          REAL,
            status         TEXT,
            code           TEXT,
            headline       TEXT,
            assignee       TEXT,
            extraction_mode TEXT,
            payload        TEXT
        )"""
    )
    conn.commit()
    return conn


def prior_billed(conn, po_number: str, exclude_invoice: str | None = None) -> float:
    """Total already committed against a PO by earlier runs.

    Only APPROVE and HOLD count. A rejected invoice consumes nothing, which is
    what makes the duplicate case safe to re-run during a demo.
    """
    rows = conn.execute(
        "SELECT invoice_number, total, status FROM runs "
        "WHERE po_ref = ? AND status IN ('APPROVE','HOLD') "
        "ORDER BY run_id",
        (po_number,),
    ).fetchall()
    seen, out = set(), 0.0
    for r in rows:
        key = r["invoice_number"]
        if key == exclude_invoice or key in seen:
            continue
        seen.add(key)
        out += float(r["total"] or 0.0)
    return out


def release_hold(run_id: int, reason: str, released_by: str) -> int:
    """A human overrides a hold and clears the invoice for payment.

    This does not edit the original run. The hold stays in the audit trail
    exactly as the process produced it, and the override is recorded as its own
    event pointing back at it. An auditor can see both what the process decided
    and what a person decided afterwards.

    Each override is also a labelled example: a hold that a human released
    unchanged is evidence the policy was tighter than the business needs. Those
    are what a later version would learn from.
    """
    conn = db()
    src = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if src is None:
        raise ValueError(f"No run #{run_id}")
    if src["status"] != "HOLD":
        raise ValueError(f"Run #{run_id} is {src['status']}, not a hold")

    payload = json.loads(src["payload"])
    payload["override"] = {
        "overrides_run_id": run_id,
        "original_code": src["code"],
        "released_by": released_by,
        "reason": reason,
        "released_at": dt.datetime.now().isoformat(timespec="seconds"),
    }

    d = Decision(
        "APPROVE", "APPROVE_HUMAN_RELEASED",
        f"Released for payment by {released_by}, overriding the hold on run #{run_id}.",
        [f"The process held this invoice: {src['headline']}",
         f"{released_by} reviewed it and released it. Reason given: {reason}",
         "The original hold is unchanged in the audit trail. This override sits "
         "alongside it, so both decisions remain visible."],
        released_by,
    )
    cur = conn.execute(
        "INSERT INTO runs (started_at, source_file, vendor, invoice_number, invoice_date,"
        " po_ref, total, status, code, headline, assignee, extraction_mode, payload)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (dt.datetime.now().isoformat(timespec="seconds"), src["source_file"],
         src["vendor"], src["invoice_number"], src["invoice_date"], src["po_ref"],
         src["total"], d.status, d.code, d.headline, d.assignee,
         src["extraction_mode"], json.dumps({**payload, "decision": asdict(d)}, default=str)),
    )
    conn.commit()
    new_id = cur.lastrowid
    conn.close()
    return new_id


def is_duplicate(conn, vendor: str, invoice_number: str) -> sqlite3.Row | None:
    if not invoice_number:
        return None
    return conn.execute(
        "SELECT * FROM runs WHERE invoice_number = ? AND vendor = ? "
        "AND status != 'REJECT' ORDER BY run_id LIMIT 1",
        (invoice_number, vendor),
    ).fetchone()


def load_pos() -> list[dict]:
    import csv
    with open(PO_CSV) as f:
        return [
            {**r, "po_value": float(r["po_value"])}
            for r in csv.DictReader(f)
        ]


# ---------------------------------------------------------------------------
# Extraction. One function, one provider, easy to swap.
# ---------------------------------------------------------------------------
EXTRACTION_PROMPT = """You are reading a single vendor invoice. Return ONLY a JSON object, no prose and no code fences.

Schema:
{
  "vendor_name": string|null,          // the SELLER, not the bill-to party
  "invoice_number": string|null,       // null if genuinely not printed
  "invoice_date": string|null,         // YYYY-MM-DD
  "po_reference": string|null,         // e.g. PO-1043
  "currency": string|null,             // ISO code, e.g. INR
  "line_items": [ {"description": string, "quantity": number, "unit_price": number, "amount": number} ],
  "subtotal": number|null,
  "tax_amount": number|null,           // TOTAL of all tax components combined (CGST + SGST + IGST + VAT + cess)
  "total": number|null,                // the total exactly as PRINTED, even if it looks wrong
  "notes": string|null
}

Rules:
- Transcribe what is printed. Do not correct, recompute, or infer any number.
- If the printed total disagrees with the line items, still return the PRINTED total.
- Use null for anything absent. Never invent an invoice number.
- Numbers must be plain JSON numbers: no currency symbols, no thousands separators.
"""


def _setting(name: str, default=None):
    """Read config from the environment locally, or Streamlit secrets once deployed."""
    v = os.environ.get(name)
    if v:
        return v
    try:
        import streamlit as st
        return st.secrets.get(name, default)
    except Exception:
        return default


def _client():
    api_key = _setting("GOOGLE_API_KEY") or _setting("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "No GOOGLE_API_KEY found. Set it as an environment variable, or in "
            ".streamlit/secrets.toml when deploying."
        )
    from google import genai
    return genai.Client(api_key=api_key)


MODEL = _setting("ZAMP_MODEL", "gemini-3.8-flash")
MODEL_CANDIDATES = [MODEL, "gemini-flash-latest", "gemini-2.5-flash",
                    "gemini-3.8-flash", "gemini-2.5-flash-lite"]

RETRYABLE = ("429", "503", "500", "quota", "resource_exhausted",
             "unavailable", "overloaded", "high demand", "deadline", "timeout")
SWITCH_MODEL = ("404", "not found", "not available", "no longer available",
                "unsupported", "permission")

def _generate(contents) -> str:
    client = _client()
    last = None
    for model_name in dict.fromkeys(MODEL_CANDIDATES):
        for attempt in range(4):
            try:
                resp = client.models.generate_content(model=model_name, contents=contents)
                if resp.text:
                    return resp.text
                raise RuntimeError("empty response")
            except Exception as e:
                last = e
                msg = str(e).lower()
                if any(k in msg for k in SWITCH_MODEL):
                    break
                if any(k in msg for k in RETRYABLE):
                    time.sleep(1.5 * (2 ** attempt))
                    continue
                raise
    raise RuntimeError(f"Every model in {MODEL_CANDIDATES} failed. Last error: {last}")


def _parse_json(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.lstrip().lower().startswith("json"):
            raw = raw.lstrip()[4:]
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"No JSON object in model output: {raw[:200]}")
    return json.loads(raw[start:end + 1])


def extract_from_text(text: str) -> dict:
    return _parse_json(_generate([EXTRACTION_PROMPT, "\n\nINVOICE TEXT:\n" + text]))


def extract_from_image(png_bytes: bytes) -> dict:
    from google.genai import types
    return _parse_json(_generate([
        EXTRACTION_PROMPT,
        types.Part.from_bytes(data=png_bytes, mime_type="image/png"),
    ]))


def render_page_png(pdf_bytes: bytes, scale: float = 2.4) -> bytes:
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(io.BytesIO(pdf_bytes))
    pil = pdf[0].render(scale=scale).to_pil()
    pdf.close()
    buf = io.BytesIO()
    pil.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def similarity(a: str, b: str) -> float:
    norm = lambda s: (
        (s or "").lower()
        .replace("pvt", "private").replace("ltd", "limited")
        .replace("&", "and").replace(".", "").replace(",", "").strip()
    )
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio()


def inr(x) -> str:
    try:
        return f"Rs {float(x):,.2f}"
    except (TypeError, ValueError):
        return "Rs -"


# ---------------------------------------------------------------------------
# The pipeline
# ---------------------------------------------------------------------------
def process(pdf_bytes: bytes, source_file: str) -> Iterator[StageResult | Decision]:
    """Yield a StageResult per stage, then a final Decision."""
    conn = db()
    t0 = time.time()
    tick = lambda: int((time.time() - t0) * 1000)

    # -- 1. Ingest ---------------------------------------------------------
    s = time.time()
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        pages = len(pdf.pages)
        text = "\n".join((p.extract_text() or "") for p in pdf.pages).strip()
    has_text = len(text) >= 40
    mode = "text" if has_text else "vision"
    yield StageResult(
        "Ingest", True,
        f"{pages} page(s), {'text layer found' if has_text else 'no text layer -- routing to vision'}",
        {"pages": pages, "chars": len(text), "extraction_mode": mode},
        int((time.time() - s) * 1000),
    )

    # -- 2. Extract --------------------------------------------------------
    s = time.time()
    try:
        if has_text:
            rec = extract_from_text(text)
        else:
            rec = extract_from_image(render_page_png(pdf_bytes))
    except Exception as e:
        yield StageResult("Extract", False, f"Extraction failed: {e}", {}, int((time.time() - s) * 1000))
        d = Decision("HOLD", "HOLD_EXTRACTION_FAILED",
                     "Could not read this invoice. Sent to AP for manual entry.",
                     [str(e)], "AP shared inbox")
        _persist(conn, source_file, {}, d, mode)
        yield d
        return

    vendor = (rec.get("vendor_name") or "").strip()
    inv_no = (rec.get("invoice_number") or "").strip() or None
    total = rec.get("total")
    yield StageResult(
        "Extract", True,
        f"{vendor or 'unknown vendor'} | {inv_no or 'NO INVOICE NUMBER'} | {inr(total)}",
        rec, int((time.time() - s) * 1000),
    )

    # -- 3. Validate (pure Python, no model) -------------------------------
    s = time.time()
    problems, checks = [], {}
    missing = [k for k, v in
               {"vendor_name": vendor, "invoice_number": inv_no, "total": total}.items()
               if not v]
    checks["missing_required_fields"] = missing

    lines = rec.get("line_items") or []
    line_sum = round(sum(float(li.get("amount") or 0) for li in lines), 2)
    subtotal = rec.get("subtotal")
    tax = rec.get("tax_amount") or 0.0
    slack = POLICY["arithmetic_slack_inr"]

    if subtotal is not None and lines:
        checks["line_sum_vs_subtotal"] = {"line_sum": line_sum, "subtotal": subtotal}
        if abs(line_sum - float(subtotal)) > slack:
            problems.append(
                f"Line items total {inr(line_sum)} but the invoice states a subtotal of {inr(subtotal)}."
            )
    if subtotal is not None and total is not None:
        expected = round(float(subtotal) + float(tax), 2)
        checks["subtotal_plus_tax_vs_total"] = {"expected": expected, "printed": total}
        if abs(expected - float(total)) > slack:
            problems.append(
                f"Subtotal {inr(subtotal)} plus tax {inr(tax)} is {inr(expected)}, "
                f"but the printed total is {inr(total)} -- a gap of {inr(abs(expected - float(total)))}."
            )

    yield StageResult(
        "Validate", not problems,
        "Arithmetic consistent" if not problems else f"{len(problems)} issue(s) found",
        {"checks": checks, "problems": problems},
        int((time.time() - s) * 1000),
    )

    # -- 4. Match ----------------------------------------------------------
    s = time.time()
    pos = load_pos()
    po_ref = (rec.get("po_reference") or "").strip() or None
    po = next((p for p in pos if p["po_number"].upper() == (po_ref or "").upper()), None)

    vendor_sim = similarity(vendor, po["vendor"]) if po else 0.0
    already = prior_billed(conn, po["po_number"], exclude_invoice=inv_no) if po else 0.0
    cumulative = round(already + float(total or 0), 2)
    ceiling = round(po["po_value"] * (1 + POLICY["po_tolerance_pct"]), 2) if po else 0.0

    match_detail = {
        "po_reference": po_ref,
        "po_found": bool(po),
        "po_vendor": po["vendor"] if po else None,
        "vendor_similarity": round(vendor_sim, 3),
        "po_value": po["po_value"] if po else None,
        "previously_billed": already,
        "this_invoice": total,
        "cumulative": cumulative,
        "tolerance_ceiling": ceiling,
        "buyer": po["buyer"] if po else None,
    }
    if po:
        msg = (f"{po['po_number']} ({po['vendor']}) | billed {inr(already)} + "
               f"{inr(total)} = {inr(cumulative)} against {inr(po['po_value'])}")
    else:
        msg = f"No PO found for reference {po_ref!r}"
    yield StageResult("Match", bool(po), msg, match_detail, int((time.time() - s) * 1000))

    # -- 5. Decide (first matching rule wins; order encodes severity) -------
    s = time.time()
    buyer = po["buyer"] if po else "AP shared inbox"
    dup = is_duplicate(conn, vendor, inv_no) if inv_no else None
    d: Decision

    if missing:
        d = Decision(
            "REJECT", "REJECT_INCOMPLETE",
            f"Rejected: the invoice is missing {', '.join(missing)}. Asked the vendor to resend.",
            [f"Required field not present on the document: {m}" for m in missing],
            "AP shared inbox",
        )
    elif dup:
        d = Decision(
            "REJECT", "REJECT_DUPLICATE",
            f"Rejected as a duplicate of run #{dup['run_id']}. No second payment raised.",
            [f"Invoice {inv_no} from {vendor} was already processed on "
             f"{dup['started_at'][:16]} with status {dup['status']}.",
             "Blocking here is what stops the same invoice being paid twice."],
            "AP shared inbox",
        )
    elif problems:
        d = Decision(
            "HOLD", "HOLD_ARITHMETIC",
            f"On hold: the invoice does not add up. Sent to {buyer} with the discrepancy marked.",
            problems + ["Not rejected -- a transcription error on the vendor's side is "
                        "usually fixed with one email, so a human sees it."],
            buyer,
        )
    elif not po_ref:
        d = Decision(
            "HOLD", "HOLD_NO_PO",
            "On hold: no purchase order referenced. Routed to AP to identify the commitment.",
            ["The invoice cites no PO, so there is nothing to match the spend against."],
            "AP shared inbox",
        )
    elif not po:
        d = Decision(
            "HOLD", "HOLD_PO_NOT_FOUND",
            f"On hold: {po_ref} is not in the procurement system.",
            [f"The invoice cites {po_ref}, which does not exist in the PO master.",
             "Either the vendor mistyped it or the PO was never raised."],
            "AP shared inbox",
        )
    elif po["status"] != "OPEN":
        d = Decision(
            "HOLD", "HOLD_PO_CLOSED",
            f"On hold: {po['po_number']} is {po['status'].lower()}.",
            [f"{po['po_number']} was closed, so further billing against it is not expected."],
            buyer,
        )
    elif vendor_sim < POLICY["vendor_match_floor"]:
        d = Decision(
            "HOLD", "HOLD_VENDOR_MISMATCH",
            f"On hold: the billing party does not match the PO vendor.",
            [f"Invoice is from {vendor!r}; {po['po_number']} was raised to {po['vendor']!r} "
             f"(similarity {vendor_sim:.0%}, floor {POLICY['vendor_match_floor']:.0%}).",
             "Name mismatches are the common shape of invoice redirection fraud, so this never auto-approves."],
            buyer,
        )
    elif cumulative > ceiling:
        over = round(cumulative - po["po_value"], 2)
        d = Decision(
            "HOLD", "HOLD_OVER_PO",
            f"On hold: this invoice takes {po['po_number']} {inr(over)} over its value. "
            f"Sent to {buyer} to approve or raise a change order.",
            [f"{po['po_number']} is worth {inr(po['po_value'])}.",
             f"{inr(already)} was already billed against it on earlier invoices.",
             f"Adding this invoice's {inr(total)} brings the total to {inr(cumulative)}.",
             f"That is {over / po['po_value']:.1%} over, against a tolerance of "
             f"{POLICY['po_tolerance_pct']:.0%}.",
             "Taken alone this invoice looks ordinary. Only the running total against the PO reveals it."],
            buyer,
        )
    elif mode == "vision" and POLICY["vision_requires_review"]:
        d = Decision(
            "HOLD", "HOLD_LOW_CONFIDENCE",
            f"On hold for a 30-second check: this invoice arrived as a scan, not a text PDF.",
            ["The document had no text layer, so the figures were read off an image.",
             "Every check passed, but image reads carry a real error rate and this one "
             "would release money, so a human confirms the total before it does.",
             f"Proposed outcome if confirmed: pay {inr(total)} against {po['po_number']}."],
            buyer,
        )
    elif float(total) > POLICY["auto_approve_ceiling_inr"]:
        d = Decision(
            "HOLD", "HOLD_ABOVE_CEILING",
            f"On hold: {inr(total)} is above the {inr(POLICY['auto_approve_ceiling_inr'])} "
            f"automation ceiling. All checks passed; {buyer} just needs to release it.",
            ["Every validation and matching check passed.",
             "The ceiling is a deliberate cap on how much one unreviewed extraction can move."],
            buyer,
        )
    else:
        headroom = round(po["po_value"] - cumulative, 2)
        d = Decision(
            "APPROVE", "APPROVE_MATCHED",
            f"Approved for payment: {inr(total)} to {vendor} against {po['po_number']}.",
            ["The invoice's own arithmetic is internally consistent.",
             f"Matched to {po['po_number']} ({po['vendor']}, similarity {vendor_sim:.0%}).",
             f"Cumulative billing {inr(cumulative)} is inside the PO value of "
             f"{inr(po['po_value'])}, leaving {inr(headroom)}.",
             f"Under the {inr(POLICY['auto_approve_ceiling_inr'])} automation ceiling."],
            buyer,
        )
    yield StageResult("Decide", d.status == "APPROVE", f"{d.status} -- {d.code}",
                      asdict(d), int((time.time() - s) * 1000))

    # -- 6. Log ------------------------------------------------------------
    s = time.time()
    run_id = _persist(conn, source_file, rec, d, mode, match_detail)
    yield StageResult("Log", True, f"Written to the audit trail as run #{run_id}",
                      {"run_id": run_id, "elapsed_ms": tick()}, int((time.time() - s) * 1000))

    yield d


def _persist(conn, source_file, rec, d: Decision, mode, match_detail=None) -> int:
    cur = conn.execute(
        "INSERT INTO runs (started_at, source_file, vendor, invoice_number, invoice_date,"
        " po_ref, total, status, code, headline, assignee, extraction_mode, payload)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            dt.datetime.now().isoformat(timespec="seconds"),
            source_file,
            (rec.get("vendor_name") or "").strip() or None,
            (rec.get("invoice_number") or "").strip() or None,
            rec.get("invoice_date"),
            (rec.get("po_reference") or "").strip() or None,
            rec.get("total"),
            d.status, d.code, d.headline, d.assignee, mode,
            json.dumps({"extracted": rec, "match": match_detail or {},
                        "decision": asdict(d), "policy": POLICY}, default=str),
        ),
    )
    conn.commit()
    return cur.lastrowid
