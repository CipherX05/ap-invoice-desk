"""
AP Invoice Desk -- a digital employee for accounts payable.

Two views:
  Run      -- drop an invoice in, watch each stage execute, read the decision.
  Dashboard -- the audit trail: every invoice this process has ever seen.
"""
from __future__ import annotations

import os
import json
import time
import sqlite3

import pandas as pd
import streamlit as st

import engine
from engine import STAGES, POLICY, Decision, StageResult, inr

st.set_page_config(page_title="AP Invoice Desk", page_icon="•", layout="wide")

SAMPLES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "invoices")

STATUS_STYLE = {
    "APPROVE": ("#0f7b33", "#e8f6ec", "APPROVED"),
    "HOLD":    ("#8a5a00", "#fdf3e0", "ON HOLD"),
    "REJECT":  ("#a32020", "#fdeaea", "REJECTED"),
}

st.markdown("""
<style>
  .block-container {padding-top: 2.2rem; max-width: 1180px;}
  .verdict {border-radius: 10px; padding: 18px 22px; margin: 6px 0 14px 0;}
  .verdict h3 {margin: 0 0 6px 0; font-size: 1.05rem; letter-spacing: .08em;}
  .verdict p  {margin: 0; font-size: 1.12rem; line-height: 1.5;
               color: #16181d !important;}
  .verdict .code-chip {background: rgba(0,0,0,.10); color: #16181d;}
  .stage {font-size: .95rem; padding: 3px 0;}
  .doc-frame {border: 1px solid rgba(128,128,128,.35); border-radius: 8px;
              overflow: hidden; margin-top: 10px;}
  .code-chip {font-family: ui-monospace, monospace; font-size: .74rem;
              background: rgba(0,0,0,.07); padding: 2px 8px; border-radius: 5px;}
  .muted {color: #6b7280; font-size: .86rem;}
  div[data-testid="stMetricValue"] {font-size: 1.5rem;}
</style>
""", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
def load_runs() -> pd.DataFrame:
    conn = engine.db()
    df = pd.read_sql_query("SELECT * FROM runs ORDER BY run_id DESC", conn)
    conn.close()
    return df


def verdict_block(d: Decision):
    colour, bg, label = STATUS_STYLE[d.status]
    st.markdown(
        f"""<div class="verdict" style="background:{bg}; border-left:5px solid {colour};">
              <h3 style="color:{colour};">{label} &nbsp;<span class="code-chip">{d.code}</span></h3>
              <p>{d.headline}</p>
            </div>""",
        unsafe_allow_html=True,
    )
    st.markdown("**Why**")
    for r in d.reasons:
        st.markdown(f"- {r}")
    if d.assignee:
        st.markdown(f'<p class="muted">Routed to <b>{d.assignee}</b> with the '
                    f'context above already assembled.</p>', unsafe_allow_html=True)


def run_view():
    left, right = st.columns([1, 1.9], gap="large")

    with left:
        st.markdown("#### Input")
        names = sorted(os.listdir(SAMPLES)) if os.path.isdir(SAMPLES) else []
        choice = st.selectbox("Sample invoice", ["-- upload my own --"] + names)
        upload = st.file_uploader("or drop a PDF", type=["pdf"], label_visibility="collapsed")

        if upload is not None:
            pdf_bytes, source = upload.read(), upload.name
        elif choice != "-- upload my own --":
            pdf_bytes, source = open(os.path.join(SAMPLES, choice), "rb").read(), choice
        else:
            pdf_bytes, source = None, None

        go = st.button("Process invoice", type="primary", use_container_width=True,
                       disabled=pdf_bytes is None)

        if pdf_bytes:
            try:
                st.markdown('<div class="doc-frame">', unsafe_allow_html=True)
                st.image(engine.render_page_png(pdf_bytes, scale=1.6),
                         use_container_width=True)
                st.markdown('</div>', unsafe_allow_html=True)
                st.markdown(f'<p class="muted">{source}</p>', unsafe_allow_html=True)
            except Exception:
                pass

        with st.expander("Operating policy"):
            st.markdown(
                f"""
- PO overbilling tolerance: **{POLICY['po_tolerance_pct']:.0%}**
- Arithmetic rounding slack: **{inr(POLICY['arithmetic_slack_inr'])}**
- Automation ceiling: **{inr(POLICY['auto_approve_ceiling_inr'])}**
- Vendor-name match floor: **{POLICY['vendor_match_floor']:.0%}**
- Scanned invoices always reviewed: **{POLICY['vision_requires_review']}**

The model extracts fields. Every number and every decision is computed in Python.
                """
            )

    with right:
        st.markdown("#### Live run")
        if not go or pdf_bytes is None:
            st.info("Pick an invoice on the left and press **Process invoice**. "
                    "Each stage appears here as it executes.")
            return

        placeholders = {s: st.empty() for s in STAGES}
        for s in STAGES:
            placeholders[s].markdown(f'<span class="muted">○ &nbsp;{s}</span>',
                                     unsafe_allow_html=True)

        final: Decision | None = None
        details: list[StageResult] = []

        for ev in engine.process(pdf_bytes, source):
            if isinstance(ev, Decision):
                final = ev
                break
            details.append(ev)
            mark = "✓" if ev.ok else "!"
            colour = "#0f7b33" if ev.ok else "#8a5a00"
            placeholders[ev.stage].markdown(
                f'<span style="color:{colour};font-weight:600;">{mark} &nbsp;{ev.stage}</span>'
                f' &nbsp;<span class="muted">{ev.summary} · {ev.ms} ms</span>',
                unsafe_allow_html=True,
            )
            time.sleep(0.18)   # purely so the stages are legible on video

        if final:
            st.divider()
            verdict_block(final)
            with st.expander("Stage detail (what each step actually saw)"):
                for sr in details:
                    st.markdown(f"**{sr.stage}** · {sr.ms} ms")
                    st.json(sr.detail, expanded=False)


def dashboard_view():
    df = load_runs()
    if df.empty:
        st.info("No runs yet. Process an invoice on the Run tab.")
        return

    total_value = df.loc[df.status == "APPROVE", "total"].sum()
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Invoices seen", len(df))
    c2.metric("Approved", int((df.status == "APPROVE").sum()))
    c3.metric("On hold", int((df.status == "HOLD").sum()))
    c4.metric("Rejected", int((df.status == "REJECT").sum()))
    c5.metric("Auto-cleared value", inr(total_value))

    overrides = int((df.code == "APPROVE_HUMAN_RELEASED").sum())
    touch = 1 - (df.code == "APPROVE_MATCHED").mean()
    line = (f"Human touch rate: **{touch:.0%}** of invoices needed a person. "
            f"The rest cleared end to end with a full audit trail.")
    if overrides:
        line += (f" **{overrides}** hold(s) were released by a human — each one is "
                 f"evidence the policy was tighter than the business needs.")
    st.caption(line)

    st.divider()
    view = df[["run_id", "started_at", "vendor", "invoice_number", "po_ref",
               "total", "status", "code", "assignee", "extraction_mode"]].copy()
    view.columns = ["Run", "When", "Vendor", "Invoice", "PO", "Total",
                    "Status", "Reason", "Owner", "Read as"]
    badge = {"APPROVE": "APPROVED", "HOLD": "ON HOLD", "REJECT": "REJECTED"}
    view["Status"] = view["Status"].map(lambda v: badge.get(v, v))
    view["When"] = view["When"].str.replace("T", "  ", regex=False).str[5:]

    def colour_status(col):
        tone = {"APPROVED": "color:#1a7f3c; font-weight:600;",
                "ON HOLD": "color:#a06a00; font-weight:600;",
                "REJECTED": "color:#c02626; font-weight:600;"}
        return [tone.get(v, "") for v in col]

    st.dataframe(
        view.style.apply(colour_status, subset=["Status"]),
        use_container_width=True, hide_index=True,
        column_config={
            "Run": st.column_config.NumberColumn(width="small"),
            "When": st.column_config.TextColumn(width="small"),
            "Vendor": st.column_config.TextColumn(width="medium"),
            "Total": st.column_config.NumberColumn(format="%.2f", width="small"),
            "Reason": st.column_config.TextColumn(width="medium"),
            "Owner": st.column_config.TextColumn(width="medium"),
            "Read as": st.column_config.TextColumn(width="small"),
        },
    )

    st.divider()
    st.markdown("#### Open an individual run")
    rid = st.selectbox("Run", df.run_id.tolist(), format_func=lambda r: f"#{r}")
    row = df[df.run_id == rid].iloc[0]
    payload = json.loads(row["payload"])
    d = payload["decision"]
    verdict_block(Decision(d["status"], d["code"], d["headline"],
                           d["reasons"], d.get("assignee")))
    if payload.get("override"):
        o = payload["override"]
        st.info(f"This is an override of run #{o['overrides_run_id']} "
                f"(`{o['original_code']}`), released by {o['released_by']}.")

    if row["status"] == "HOLD":
        st.markdown("**Human decision**")
        st.caption("A hold is a request for judgement, not a dead end. "
                   "Releasing it does not erase the hold — the override is "
                   "recorded as its own entry pointing back at it.")
        with st.form(f"release_{rid}"):
            who = st.text_input("Released by", value=row["assignee"] or "AP")
            why = st.text_input("Reason", placeholder="e.g. Change order CO-118 raised; overrun approved")
            submitted = st.form_submit_button("Release for payment", type="primary")
        if submitted:
            if not why.strip():
                st.error("A reason is required. An override with no reason is not an audit trail.")
            else:
                new_id = engine.release_hold(rid, why.strip(), who.strip() or "AP")
                st.success(f"Released as run #{new_id}.")
                st.rerun()

    a, b = st.columns(2)
    with a:
        st.markdown("**Extracted record**")
        st.json(payload["extracted"], expanded=False)
    with b:
        st.markdown("**PO match**")
        st.json(payload["match"], expanded=False)


# ---------------------------------------------------------------------------
st.markdown("## AP Invoice Desk")
st.markdown(
    '<p class="muted">A digital employee for accounts payable. It takes an invoice, '
    'reads it, checks it against the purchase order, and either clears it for payment '
    'or hands it to the right person with the reasoning already assembled. '
    'Every decision is logged.</p>',
    unsafe_allow_html=True,
)

tab_run, tab_dash = st.tabs(["Run", "Dashboard"])
with tab_run:
    run_view()
with tab_dash:
    dashboard_view()

with st.sidebar:
    st.markdown("### Reset")
    st.caption("Clears the audit trail so a demo starts from zero. "
               "The split-PO case depends on run history, so run the samples in order.")
    if st.button("Clear all runs"):
        conn = engine.db()
        conn.execute("DELETE FROM runs")
        conn.commit()
        conn.close()
        st.success("Audit trail cleared.")
        st.rerun()

    st.divider()
    st.markdown("### Demo order")
    st.markdown("""
1. `INV-2104_bluepeak` — happy path
2. `INV-2188_acme_part1` — approves
3. `INV-2241_acme_part2` — **over-PO, only visible cumulatively**
4. `INV-2104_bluepeak_RESENT` — duplicate
5. `INV-2291_northwind_SCANNED` — no text layer
6. `INV-2310_vertex_BADMATH` — arithmetic
7. `INV-NONE_suraj` — missing field
8. `INV-2333_orion_VARIANT` — fuzzy vendor match
""")
