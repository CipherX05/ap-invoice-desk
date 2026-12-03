# AP Invoice Desk

A digital employee for accounts payable. It takes a vendor invoice, reads it,
checks it against the purchase order, and either clears it for payment or hands
it to the named buyer with the reasoning already assembled. Every decision is
logged to an audit trail.

Built for the Zamp AI Solutions Analyst case study, PS-1.

---

## The one design rule

**The model extracts. Python decides.**

The LLM does exactly one job: turn an unstructured invoice into a typed record.
Every number after that — line-item sums, tax checks, tolerance bands,
cumulative consumption against a PO — is computed in Python, and every decision
comes from an explicit rule with a named reason code.

A language model is never asked to do arithmetic it can get subtly wrong, and
never asked to approve a payment. That boundary is the whole design.

---

## The loop

    Ingest  ->  Extract  ->  Validate  ->  Match  ->  Decide  ->  Log

- **Ingest** — open the PDF, check whether it has a text layer. No text layer
  means it is a scan, and it routes down the vision path.
- **Extract** — one LLM call returns a typed record. The prompt tells it to
  transcribe the printed total *even when it looks wrong*, so a vendor's own
  arithmetic error survives to the validation stage instead of being silently
  corrected.
- **Validate** — pure Python. Do the line items sum to the subtotal? Does
  subtotal plus tax equal the printed total, within a rupee of rounding slack?
- **Match** — find the PO, score the vendor name against the PO's vendor, and
  compute what has *already* been billed against that PO by earlier runs.
- **Decide** — first matching rule wins. Rule order encodes severity.
- **Log** — the full extracted record, the match arithmetic, the decision and
  the policy in force are written to SQLite.

---

## Edge cases built and handled

| # | Scenario | Outcome | Why it is interesting |
|---|---|---|---|
| 1 | **Split PO** — a vendor bills one PO across two invoices | `HOLD_OVER_PO` | The second invoice looks completely ordinary on its own. Only the running total against the PO reveals the overrun. This needs state across runs, which is what the audit trail is for. |
| 2 | **Scanned invoice** — no text layer | `HOLD_LOW_CONFIDENCE` | Routes to a vision read, passes every check, and is *still* held. An image read carries a real error rate and this one would release money. |
| 3 | **Duplicate** — the same invoice resent | `REJECT_DUPLICATE` | Blocked against vendor plus invoice number. Rejected runs consume no PO budget, so a mistaken reject does not corrupt later matching. |
| 4 | **Arithmetic mismatch** — printed total ≠ subtotal + tax | `HOLD_ARITHMETIC` | Held, not rejected. A transcription slip on the vendor's side is usually one email to fix. |
| 5 | **Missing invoice number** | `REJECT_INCOMPLETE` | Nothing to deduplicate against, so it cannot be safely processed at all. |
| 6 | **Vendor name variant** — "Orion Components Limited" vs "Orion Components Ltd" | `APPROVE` | Fuzzy match with a normaliser resolves it. Below an 85% floor it would hold instead, because name mismatches are the common shape of invoice-redirection fraud. |

---

## Running it

### Locally

```bash
pip install -r requirements.txt
export GOOGLE_API_KEY="your-key"       # aistudio.google.com/apikey
python make_test_data.py               # writes data/po_master.csv + 8 invoice PDFs
streamlit run app.py
```

### Deploying (Streamlit Community Cloud — fastest route to a live link)

1. Push this folder to a **public** GitHub repo.
2. Run `python make_test_data.py` locally first and commit the `data/` folder,
   so the deployed app ships with its sample invoices.
3. Go to share.streamlit.io, connect the repo, set the main file to `app.py`.
4. Under **Advanced settings → Secrets**, paste:
   ```toml
   GOOGLE_API_KEY = "your-key"
   ```
5. Deploy. Open the link on your phone to confirm it works outside your laptop.

Add `runs.db` to `.gitignore` so you deploy with an empty audit trail.

---

## Demo order

The split-PO case depends on run history, so run these in sequence. **Clear all
runs** in the sidebar first.

1. `INV-2104_bluepeak` — happy path, approves
2. `INV-2188_acme_part1` — approves against PO-1043
3. `INV-2241_acme_part2` — **the interesting one.** Ordinary-looking invoice,
   held because cumulative billing breaches PO-1043
4. `INV-2104_bluepeak_RESENT` — duplicate, rejected
5. `INV-2291_northwind_SCANNED` — no text layer, vision path, held
6. `INV-2310_vertex_BADMATH` — arithmetic mismatch, held
7. `INV-NONE_suraj` — missing invoice number, rejected
8. `INV-2333_orion_VARIANT` — fuzzy vendor match, approves

Then open the **Dashboard** tab to show the audit trail and the human touch rate.

---

## What I would build next

- **Learning from overrides.** Every hold a human releases unchanged is a
  labelled example that the tolerance was too tight. Those should feed back into
  the policy rather than sitting in the log.
- **Confidence per field, not per document.** Right now a vision read holds the
  whole invoice. Holding only on the fields the model was unsure about would cut
  the touch rate further.
- **Real connectors.** The PO master is a CSV. In production it is SAP or Coupa,
  and the match stage becomes an API call with the same interface.
- **Three-way match.** Invoice against PO is two-way. Adding goods-receipt data
  would catch billing for undelivered goods, which this cannot see.

---

## Assumptions made

- The PO master is the authority on what was committed. The invoice never
  overrides it.
- Rejected invoices consume no PO budget; held invoices do, because a hold is
  expected to be released.
- `auto_approve_ceiling_inr` is a cap on blast radius, not a correctness
  threshold. A clean invoice above it is still held, because the cost of one
  bad extraction scales with the amount.
- Currency is INR throughout. Multi-currency would need an FX source and a
  decision about which rate date governs tolerance.
