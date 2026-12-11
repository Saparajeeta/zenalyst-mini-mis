"""Step 6: render a self-contained offline dashboard.html.

Parity guarantee: KPI numbers, top-5 vendors and exceptions are read back from the
exported mis_summary.json / matches.csv / exceptions.csv on disk (never a separate
calculation), then enriched with BRS, ageing and SAP->Tally->Bank trace from SQLite.
No external CSS/JS/fonts: opens directly via file:// or any static server.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from .common import format_indian


def build_dashboard(conn: sqlite3.Connection, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    summary = json.loads((out / "mis_summary.json").read_text(encoding="utf-8"))
    with (out / "matches.csv").open(newline="", encoding="utf-8") as f:
        matches = list(csv.DictReader(f))
    with (out / "exceptions.csv").open(newline="", encoding="utf-8") as f:
        exceptions = list(csv.DictReader(f))

    mis_rows = {
        r["month"]: dict(r) for r in conn.execute("SELECT month, book_closing_paise, brs_json FROM mis_monthly")
    }
    audit = {}
    for m in summary:
        brs = json.loads(mis_rows[m]["brs_json"]) if m in mis_rows else {}
        audit[m] = {"brs": brs}

    # Recompute compact ageing/counts from open_items.csv (itself exported from the same run).
    open_path = out / "open_items.csv"
    if open_path.exists():
        with open_path.open(newline="", encoding="utf-8") as f:
            for it in csv.DictReader(f):
                m = it["month"]
                a = audit.setdefault(m, {})
                key = "ar" if it["kind"] == "receivable" else "ap"
                blk = a.setdefault(key, {"count": 0, "part_paid": 0, "overdue_gross": 0.0, "ageing": {"0-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}, "top": []})
                gross = float(it["gross_amount"])
                blk["count"] += 1
                blk["ageing"][it["age_bucket"]] += gross
                if float(it["allocated_by_month_end"]) > 0:
                    blk["part_paid"] += 1
                if it["overdue"] == "True":
                    blk["overdue_gross"] += gross
                blk["top"].append({
                    "doc_no": it["doc_no"], "ref": it["reference"], "party": it["party"],
                    "due": it["due_date"], "gross": gross, "gross_fmt": format_indian(int(round(gross * 100))),
                    "paid": float(it["allocated_by_month_end"]), "age": int(it["age_days"]), "overdue": it["overdue"] == "True",
                })
        for m, a in audit.items():
            for key in ("ar", "ap"):
                if key in a:
                    a[key]["top"].sort(key=lambda x: (-x["gross"], x["due"]))
                    a[key]["top"] = a[key]["top"][:15]

    # Compact record lookup for exceptions and trace search: resolved display names + IDs/refs only.
    # Raw per-row bank narrations and running balances stay in the local DB, not in publishable HTML.
    cat_labels = {
        "bank_charges": "Bank charges", "interest": "FD interest", "salaries": "Salaries",
        "gst": "GST payment", "tds": "TDS deposit", "pf_esi": "PF & ESI",
        "rent": "Rent", "loan_emi": "Loan EMI", "unresolved": "Unresolved bank line",
    }
    records: dict[str, dict] = {}
    for r in conn.execute(
        """SELECT i.doc_no AS id, i.reference AS ref, i.posting_date AS dt, p.name AS party,
                  i.gross_paise AS amt, i.doc_type AS kind, i.net_paise AS net
           FROM invoices i JOIN parties p ON p.party_id=i.party_id"""
    ):
        records[f"sap:{r['id']}"] = {
            "id": r["id"], "date": r["dt"], "party": r["party"], "amount": r["amt"] / 100,
            "amount_fmt": format_indian(r["amt"]),
            "label": f"{r['kind']} invoice {r['ref']} (gross; net {format_indian(r['net'])})",
            "search": f"{r['id']} {r['ref']} {r['party']}".lower(),
        }
    for r in conn.execute(
        "SELECT v.*, p.name AS party_name FROM vouchers v LEFT JOIN parties p ON p.party_id = v.party_id"
    ):
        flow = "money in" if r["direction"] == "in" else "money out"
        records[f"tally:{r['voucher_no']}"] = {
            "id": r["voucher_no"], "date": r["txn_date"], "party": r["ledger"], "amount": r["amount_paise"] / 100,
            "amount_fmt": format_indian(r["amount_paise"]),
            "label": f"{r['voucher_type']} ({flow})",
            "search": f"{r['voucher_no']} {r['ledger']} {r['party_name'] or ''}".lower(),
        }
    for r in conn.execute(
        "SELECT b.*, p.name AS party_name FROM bank_lines b LEFT JOIN parties p ON p.party_id = b.party_id"
    ):
        flow = "credit (money in)" if r["direction"] == "in" else "debit (money out)"
        who = r["party_name"] or cat_labels.get(r["category"], (r["category"] or "bank line").replace("_", " ").title())
        ref = (r["ref_no"] or "").strip()
        records[f"bank:{r['txn_id']}"] = {
            "id": r["txn_id"], "date": r["txn_date"], "party": who, "amount": r["amount_paise"] / 100,
            "amount_fmt": format_indian(r["amount_paise"]),
            "label": f"Bank {flow}" + (f" · ref {ref}" if ref else ""),
            "search": f"{r['txn_id']} {who} {ref} {r['category'] or ''}".lower(),
        }

    exc_view = []
    for e in exceptions:
        rec = records.get(f"{e['source']}:{e['record_id']}", {})
        exc_view.append({
            **e,
            "month": (rec.get("date") or "")[:7],
            "date": rec.get("date", ""),
            "party": rec.get("party", ""),
            "amount": rec.get("amount", 0),
            "amount_fmt": rec.get("amount_fmt", ""),
        })

    trace_links = [
        {
            "mid": m["match_id"], "ls": m["left_source"], "li": m["left_id"],
            "rs": m["right_source"], "ri": m["right_id"], "mt": m["match_type"],
            "conf": m["confidence"], "why": m["reason"],
        }
        for m in matches
    ]
    exc_by_rec = {f"{e['source']}:{e['record_id']}": {"type": e["exception_type"], "note": e["note"]} for e in exceptions}

    ingest_audit = {
        r["source"]: {"rows": r["row_count"], "sha256": r["sha256"][:12], "formats": json.loads(r["date_formats"])}
        for r in conn.execute("SELECT source, row_count, sha256, date_formats FROM ingest_audit")
    }
    dq_notes = {}
    for r in conn.execute("SELECT source, notes_json FROM ingest_audit"):
        dq_notes[r["source"]] = json.loads(r["notes_json"])

    checks_info = {"failed": [], "export_ok": True}
    rep_path = out / "run_report.json"
    if rep_path.exists():
        try:
            rep = json.loads(rep_path.read_text(encoding="utf-8"))
            failed_map = rep.get("checks_failed") or {}
            checks_info = {
                "failed": sorted(failed_map),
                "export_ok": "export_readback_parity" not in failed_map,
                "strict": bool(rep.get("strict", False)),
            }
        except (ValueError, OSError):
            pass

    payload = {
        "summary": summary,
        "checks": checks_info,
        "months": sorted(summary.keys()),
        "audit": audit,
        "exceptions": exc_view,
        "links": trace_links,
        "records": records,
        "exc_by_rec": exc_by_rec,
        "ingest": ingest_audit,
        "dq": dq_notes,
    }
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")

    page = HTML_TEMPLATE.replace("__DATA_JSON__", data_json)
    target = out / "dashboard.html"
    target.write_text(page, encoding="utf-8")
    return target


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mini MIS Dashboard · SAP – Tally – Bank</title>
<style>
  :root {
    --bg:#f4f6f9; --card:#ffffff; --ink:#17202b; --muted:#5d6b7a; --line:#e3e8ef;
    --navy:#102a43; --accent:#1f6feb; --good:#137333; --bad:#b42318; --warn:#9a6700;
    --good-bg:#e8f5ee; --bad-bg:#fdecea; --warn-bg:#fff6df; --info-bg:#eaf1fd;
  }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--ink); font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif; font-variant-numeric:tabular-nums; }
  header { background:var(--navy); color:#fff; padding:18px 28px; display:flex; flex-wrap:wrap; gap:14px; align-items:center; justify-content:space-between; }
  header h1 { margin:0; font-size:20px; font-weight:650; letter-spacing:.2px; }
  header .sub { color:#bcccdc; font-size:12.5px; margin-top:3px; }
  .controls { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  select, input[type=search] { padding:8px 10px; border:1px solid var(--line); border-radius:7px; font:inherit; background:#fff; color:var(--ink); }
  header select { border-color:#486581; }
  main { max-width:1280px; margin:0 auto; padding:20px 24px 40px; }
  .parity { font-size:12px; color:var(--muted); margin:0 0 14px; display:flex; justify-content:space-between; flex-wrap:wrap; gap:8px; }
  .ok-pill { background:var(--good-bg); color:var(--good); border-radius:99px; padding:2px 9px; font-weight:600; }
  .warn-pill { background:var(--warn-bg); color:var(--warn); border-radius:99px; padding:2px 9px; font-weight:600; }
  .grid-kpi { display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px; margin-bottom:16px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
  .kpi { padding:12px 12px; }
  .kpi .lbl { font-size:11px; color:var(--muted); font-weight:600; text-transform:uppercase; letter-spacing:.3px; }
  .kpi .val { font-size:18px; font-weight:700; margin:6px 0 3px; white-space:nowrap; }
  .kpi .val.neg { color:var(--bad); }
  .kpi .meta { font-size:12px; color:var(--muted); }
  .up { color:var(--good); } .down { color:var(--bad); } .flat { color:var(--muted); }
  .row { display:grid; grid-template-columns:1fr 1fr; gap:14px; margin-bottom:14px; }
  .row-3 { display:grid; grid-template-columns:1.25fr 1fr 1fr; gap:14px; margin-bottom:14px; }
  @media (max-width: 980px) { .row, .row-3 { grid-template-columns:1fr; } }
  h2 { font-size:15px; margin:0 0 4px; }
  h3 { font-size:13px; margin:12px 0 6px; color:var(--navy); }
  .hint { font-size:12px; color:var(--muted); margin:0 0 10px; }
  table { width:100%; border-collapse:collapse; font-size:12.5px; }
  th { text-align:left; color:var(--muted); font-weight:600; border-bottom:1px solid var(--line); padding:7px 6px; white-space:nowrap; }
  td { padding:7px 6px; border-bottom:1px solid #eef2f6; vertical-align:top; }
  td.num, th.num { text-align:right; white-space:nowrap; }
  tr.total td { font-weight:700; background:#f8fafc; border-top:2px solid var(--line); }
  .badge { display:inline-block; padding:2px 7px; border-radius:5px; font-size:11.5px; font-weight:600; white-space:nowrap; }
  .b-unmatched { background:var(--bad-bg); color:var(--bad); }
  .b-duplicate { background:var(--warn-bg); color:var(--warn); }
  .b-amount_mismatch { background:#fff0e5; color:#b54708; }
  .b-needs_review { background:var(--info-bg); color:#175cd3; }
  .b-exact { background:var(--good-bg); color:var(--good); }
  .b-fuzzy { background:var(--info-bg); color:#175cd3; }
  .b-review { background:var(--warn-bg); color:var(--warn); }
  .bar-row { display:flex; align-items:center; gap:8px; margin:5px 0; font-size:12px; }
  .bar-row .bl { width:42px; color:var(--muted); }
  .bar-track { flex:1; height:9px; background:#edf1f6; border-radius:5px; overflow:hidden; }
  .bar-fill { height:100%; background:var(--accent); border-radius:5px; }
  .bar-fill.ap { background:#7c5cbf; }
  .bar-row .bv { width:100px; text-align:right; }
  .toolbar { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin:8px 0 10px; }
  .toolbar input[type=search] { min-width:220px; flex:1; }
  .legend { display:flex; gap:14px; font-size:12px; color:var(--muted); margin-top:6px; flex-wrap:wrap; }
  .dot { display:inline-block; width:10px; height:10px; border-radius:2px; margin-right:5px; vertical-align:-1px; }
  svg { width:100%; height:auto; display:block; }
  details { margin-top:8px; }
  summary { cursor:pointer; font-size:12.5px; color:var(--accent); font-weight:600; }
  .trace-item { border:1px solid var(--line); border-radius:8px; padding:10px 12px; margin:8px 0; background:#fbfcfe; }
  .chain { display:flex; flex-wrap:wrap; gap:8px; align-items:stretch; margin-top:6px; }
  .node { flex:1; min-width:210px; background:#fff; border:1px solid var(--line); border-radius:7px; padding:8px 10px; font-size:12px; }
  .node b { font-size:12.5px; }
  .node .why { color:var(--muted); margin-top:4px; }
  .muted { color:var(--muted); } .small { font-size:12px; } .mono { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:12px; }
  footer { max-width:1280px; margin:0 auto; padding:0 24px 30px; color:var(--muted); font-size:11.5px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Mini MIS Dashboard <span class="muted" style="font-weight:400;font-size:14px;color:#bcccdc">· Construction Co. Current Account</span></h1>
    <div class="sub">SAP invoices ↔ Tally bank book ↔ Bank statement · All amounts in INR (₹), Indian digit grouping</div>
  </div>
  <div class="controls">
    <label for="monthSel" style="font-size:13px;color:#d9e2ec">MIS month</label>
    <select id="monthSel"></select>
  </div>
</header>
<main>
  <div class="parity">
    <span id="parityLine"></span>
    <span id="cutoffLine"></span>
  </div>

  <section class="grid-kpi" id="kpiGrid"></section>

  <section class="row-3">
    <div class="card">
      <h2>Monthly trend: accrual vs cash</h2>
      <p class="hint">Revenue &amp; expenses are SAP net (ex-GST) by posting month; cash flow &amp; balance follow bank dates.</p>
      <div id="trendChart"></div>
      <div class="legend">
        <span><i class="dot" style="background:#1f6feb"></i>Revenue (net)</span>
        <span><i class="dot" style="background:#f79009"></i>Expenses (net)</span>
        <span><i class="dot" style="background:#137333"></i>Closing bank</span>
        <span><i class="dot" style="background:#b42318"></i>Negative net cash flow</span>
      </div>
      <div id="trendTable" style="margin-top:10px"></div>
    </div>
    <div class="card">
      <h2>Working capital: AR vs AP</h2>
      <p class="hint">Gross of open invoices as at month end (part-paid stays at full gross until covered net of TDS).</p>
      <div id="wcChart"></div>
      <div id="wcSummary" style="margin-top:8px"></div>
    </div>
    <div class="card">
      <h2>Top 5 vendors · <span class="js-month"></span></h2>
      <p class="hint">By SAP net purchase posted in the selected month (exact order from <span class="mono">mis_summary.json</span>).</p>
      <div id="topVendors"></div>
    </div>
  </section>

  <section class="row">
    <div class="card">
      <h2>Bank reconciliation (book → bank) · <span class="js-month"></span></h2>
      <p class="hint">Starts from raw Tally bank-book balance and explains every rupee to the statement closing balance.</p>
      <div id="brsBox"></div>
    </div>
    <div class="card">
      <h2>Open-item ageing · <span class="js-month"></span></h2>
      <p class="hint">Age from SAP posting date to month end. Overdue = due date before month end.</p>
      <div id="ageingBox"></div>
    </div>
  </section>

  <section class="card" style="margin-bottom:14px">
    <h2>Exceptions requiring finance action</h2>
    <p class="hint">One most-specific exception per record from <span class="mono">exceptions.csv</span>. Unpaid invoices are intentionally not exceptions.</p>
    <div class="toolbar">
      <select id="excMonthSel"><option value="selected">Selected month</option><option value="all">All months</option></select>
      <select id="excTypeSel">
        <option value="all">All types</option>
        <option value="unmatched">unmatched</option>
        <option value="duplicate">duplicate</option>
        <option value="amount_mismatch">amount_mismatch</option>
        <option value="needs_review">needs_review</option>
      </select>
      <input type="search" id="excSearch" placeholder="Filter by ID, party, note…">
      <span class="small muted" id="excCount"></span>
    </div>
    <div style="overflow-x:auto">
      <table>
        <thead><tr><th>Month / Date</th><th>Source · Record</th><th>Type</th><th>Party / Description</th><th class="num">Amount (₹)</th><th>Actionable note</th></tr></thead>
        <tbody id="excBody"></tbody>
      </table>
    </div>
  </section>

  <section class="card">
    <h2>Trace any record: SAP → Tally → Bank</h2>
    <p class="hint">Search invoice no, reference, voucher no, bank Txn ID, cheque no or party (e.g. <span class="mono">INV-2113</span>, <span class="mono">PMT-1888</span>, <span class="mono">T26070400053</span>).</p>
    <div class="toolbar">
      <input type="search" id="traceSearch" placeholder="Type an ID, reference, cheque no or party name…">
      <span class="small muted" id="traceCount"></span>
    </div>
    <div id="traceResults"></div>
  </section>
</main>
<footer id="footerLine"></footer>

<script id="mis-data" type="application/json">__DATA_JSON__</script>
<script>
(function () {
  "use strict";
  const D = JSON.parse(document.getElementById("mis-data").textContent);
  const months = D.months;
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  function inr(n) {
    const neg = n < 0; const abs = Math.abs(Math.round((Number(n) || 0) * 100));
    let ru = Math.floor(abs / 100).toString(); const pa = String(abs % 100).padStart(2, "0");
    if (ru.length > 3) {
      const last = ru.slice(-3); let head = ru.slice(0, -3); const parts = [];
      while (head.length > 2) { parts.unshift(head.slice(-2)); head = head.slice(0, -2); }
      if (head) parts.unshift(head); ru = parts.join(",") + "," + last;
    }
    return (neg ? "−" : "") + ru + "." + pa;
  }
  const cr = (n) => "₹" + (n / 10000000).toFixed(2) + " Cr";
  const shortAbs = (n) => { const a = Math.abs(n); return "₹" + (a >= 10000000 ? (a / 10000000).toFixed(2) + " Cr" : (a / 100000).toFixed(2) + " L"); };
  const signedShort = (d) => (d < -0.005 ? "−" : "+") + shortAbs(d);
  function niceStep(raw) {
    const pow = Math.pow(10, Math.floor(Math.log10(Math.max(raw, 1))));
    const n = raw / pow;
    const mult = n <= 1 ? 1 : n <= 1.5 ? 1.5 : n <= 2 ? 2 : n <= 2.5 ? 2.5 : n <= 3 ? 3 : n <= 4 ? 4 : n <= 5 ? 5 : n <= 6 ? 6 : n <= 8 ? 8 : 10;
    return mult * pow;
  }
  const axisLbl = (v) => v === 0 ? "0" : (v >= 10000000 ? String(Number((v / 10000000).toFixed(2))) + " Cr" : v >= 100000 ? String(Number((v / 100000).toFixed(1))) + " L" : inr(v));
  function mom(curr, prev, lowerIsBetter) {
    if (prev == null) return '<span class="flat">First month in pack</span>';
    const d = curr - prev;
    if (Math.abs(d) < 0.005) return '<span class="flat">No change MoM</span>';
    const good = lowerIsBetter ? d < 0 : d > 0;
    return '<span class="' + (good ? "up" : "down") + '">' + (d > 0 ? "▲ ₹" : "▼ ₹") + inr(Math.abs(d)) + " MoM</span>";
  }

  const monthSel = document.getElementById("monthSel");
  months.forEach((m) => { const o = document.createElement("option"); o.value = m; o.textContent = m; monthSel.appendChild(o); });
  monthSel.value = months[months.length - 1];

  function renderKPIs(m) {
    const idx = months.indexOf(m);
    const s = D.summary[m];
    const p = idx > 0 ? D.summary[months[idx - 1]] : null;
    const au = D.audit[m] || {};
    const brs = au.brs || {};
    const ar = au.ar || {count:0, part_paid:0}, ap = au.ap || {count:0, part_paid:0};
    const margin = s.revenue ? ((s.revenue - s.expenses) / s.revenue) * 100 : 0;
    const clearing = D.exceptions.filter((e) => e.month === m && e.source === "tally" && e.exception_type === "unmatched");
    const clearingSum = clearing.reduce((a, e) => a + (Number(e.amount) || 0), 0);
    const unrecMeta = '<b>' + s.unreconciled_count + '</b> bank line(s) dated in month · cumulative ' +
      (brs.cumulative_unreconciled_bank_count ?? 0) + ' (₹' + inr(brs.cumulative_unreconciled_bank_amount || 0) + ')' +
      (clearing.length ? '<br>+ ' + clearing.length + ' book voucher(s) in clearing: ₹' + inr(clearingSum) : '');
    const cards = [
      {lbl:"Revenue (net, ex-GST)", val:s.revenue, meta:mom(s.revenue, p && p.revenue, false) + ' · margin ' + margin.toFixed(1) + '%'},
      {lbl:"Expenses (net, ex-GST)", val:s.expenses, meta:mom(s.expenses, p && p.expenses, true) + ' · SAP purchase posted'},
      {lbl:"Net cash flow (bank)", val:s.net_cash_flow, signed:true, meta:(s.net_cash_flow < 0 ? '<span class="down">Cash outflow</span>' : '<span class="up">Cash inflow</span>') + ' · book P&amp;L ≠ cash'},
      {lbl:"Closing bank balance", val:s.closing_bank_balance, meta:'Tally book ₹' + inr(brs.book_closing || 0) + ' · BRS diff ' + ((brs.difference_paise ?? 0) === 0 ? '₹0.00' : (brs.difference_paise < 0 ? '-₹' + inr(-brs.difference_paise / 100) : '₹' + inr(brs.difference_paise / 100)))},
      {lbl:"Receivables (gross, incl. GST)", val:s.receivables_outstanding, meta:mom(s.receivables_outstanding, p && p.receivables_outstanding, true) + ' · ' + ar.count + ' open (' + ar.part_paid + ' part-paid)'},
      {lbl:"Payables (gross, incl. GST)", val:s.payables_outstanding, meta:mom(s.payables_outstanding, p && p.payables_outstanding, true) + ' · ' + ap.count + ' open (' + ap.part_paid + ' part-paid)'},
      {lbl:"Unreconciled bank lines", val:s.unreconciled_amount, meta:unrecMeta},
    ];
    document.getElementById("kpiGrid").innerHTML = cards.map((c) =>
      '<div class="card kpi"><div class="lbl">' + esc(c.lbl) + '</div>' +
      '<div class="val ' + (c.signed && c.val < 0 ? "neg" : "") + '">₹' + inr(c.val) + '</div>' +
      '<div class="meta">' + c.meta + '</div></div>'
    ).join("");
    document.querySelectorAll(".js-month").forEach((el) => { el.textContent = m; });
    const chk = D.checks || {failed:[], export_ok:true};
    const parityPill = chk.failed.length
      ? '<span class="warn-pill">⚠ ' + chk.failed.length + ' check warning(s) — see run_report.json</span>' + (chk.export_ok ? ' KPIs read from mis_summary.json · ' : ' ')
      : '<span class="ok-pill">✓ Matches mis_summary.json exactly</span> ';
    const brsZero = (brs.difference_paise ?? 0) === 0;
    const brsText = brsZero
      ? 'BRS book→bank closes to ₹0.00 · '
      : 'BRS unexplained diff ' + (brs.difference_paise < 0 ? '-₹' + inr(-brs.difference_paise / 100) : '₹' + inr(brs.difference_paise / 100)) + ' · ';
    document.getElementById("parityLine").innerHTML =
      parityPill + 'Showing <b>' + m + '</b> · ' + brsText +
      'Sources: ' + Object.entries(D.ingest).map(([k,v]) => k.toUpperCase() + ' ' + v.rows).join(' · ');
    document.getElementById("cutoffLine").textContent = "Cut-off: " + (brs.as_of || m) + " (items clearing later remain open)";
  }

  function renderTrend(sel) {
    const W = 560, H = 235, padL = 52, padR = 12, padT = 14, padB = 30;
    const innerW = W - padL - padR, innerH = H - padT - padB;
    const maxV = Math.max(...months.flatMap((m) => {
      const s = D.summary[m]; return [s.revenue, s.expenses, s.closing_bank_balance];
    }), 1);
    const yStep = niceStep(maxV / 3);
    const yMax = yStep * Math.max(1, Math.ceil(maxV / yStep - 1e-9));
    const yTicks = [];
    for (let v = 0; v <= yMax + yStep * 1e-6; v += yStep) yTicks.push(v);
    const y = (v) => padT + innerH - Math.min(1, Math.max(0, v / yMax)) * innerH;
    const step = innerW / Math.max(1, months.length);
    let svg = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="Monthly revenue, expenses and closing bank trend">';
    months.forEach((m, i) => {
      if (m !== sel) return;
      const x0 = padL + step * i + 2;
      svg += '<rect x="' + x0 + '" y="' + padT + '" width="' + (step - 4) + '" height="' + innerH + '" fill="#eaf1fd" rx="4"/>';
    });
    yTicks.forEach((tv) => {
      const yy = y(tv);
      svg += '<line x1="' + padL + '" y1="' + yy + '" x2="' + (W - padR) + '" y2="' + yy + '" stroke="#e3e8ef"/>';
      svg += '<text x="' + (padL - 6) + '" y="' + (yy + 4) + '" text-anchor="end" font-size="10.5" fill="#486581">' + axisLbl(tv) + '</text>';
    });
    const pts = [];
    months.forEach((m, i) => {
      const s = D.summary[m]; const cx = padL + step * i + step / 2; const bw = Math.min(22, step / 4);
      const ry = y(s.revenue), ey = y(s.expenses); const active = m === sel;
      const op = active ? "1" : "0.65";
      svg += '<g opacity="' + op + '">';
      svg += '<rect x="' + (cx - bw - 2) + '" y="' + ry + '" width="' + bw + '" height="' + (padT + innerH - ry) + '" fill="#1f6feb" rx="2"><title>' + m + ' revenue ₹' + inr(s.revenue) + '</title></rect>';
      svg += '<rect x="' + (cx + 2) + '" y="' + ey + '" width="' + bw + '" height="' + (padT + innerH - ey) + '" fill="#f79009" rx="2"><title>' + m + ' expenses ₹' + inr(s.expenses) + '</title></rect>';
      svg += '</g>';
      if (s.net_cash_flow < 0) {
        svg += '<rect x="' + (cx - bw) + '" y="' + (padT + innerH + 3) + '" width="' + (2 * bw) + '" height="3" fill="#b42318"><title>Net cash outflow ₹' + inr(s.net_cash_flow) + '</title></rect>';
      }
      pts.push([cx, y(s.closing_bank_balance), m, s.closing_bank_balance]);
      svg += '<text x="' + cx + '" y="' + (H - 10) + '" text-anchor="middle" font-size="10.5" font-weight="' + (active ? "700" : "400") + '" fill="' + (active ? "#102a43" : "#5d6b7a") + '">' + m + '</text>';
    });
    svg += '<polyline fill="none" stroke="#137333" stroke-width="2.2" points="' + pts.map((p) => p[0] + ',' + p[1]).join(' ') + '"/>';
    pts.forEach((p) => {
      const active = p[2] === sel;
      svg += '<circle cx="' + p[0] + '" cy="' + p[1] + '" r="' + (active ? "4.5" : "3.4") + '" fill="#137333" stroke="#fff" stroke-width="' + (active ? "1.5" : "0") + '"><title>' + p[2] + ' closing bank ₹' + inr(p[3]) + '</title></circle>';
    });
    svg += "</svg>";
    document.getElementById("trendChart").innerHTML = svg;
    document.getElementById("trendTable").innerHTML =
      '<table><thead><tr><th>Month</th><th class="num">Revenue</th><th class="num">Expenses</th><th class="num">Net cash flow</th><th class="num">Closing bank</th></tr></thead><tbody>' +
      months.map((m) => { const s = D.summary[m]; return '<tr' + (m === sel ? ' style="background:#f0f5ff;font-weight:600"' : "") + '><td style="white-space:nowrap">' + m + '</td><td class="num">' + inr(s.revenue) + '</td><td class="num">' + inr(s.expenses) +
        '</td><td class="num ' + (s.net_cash_flow < 0 ? "down" : "up") + '">' + inr(s.net_cash_flow) + '</td><td class="num">' + inr(s.closing_bank_balance) + '</td></tr>'; }).join("") +
      "</tbody></table>";

    // AR vs AP chart (selected month at full opacity, others muted for context).
    const maxW = Math.max(...months.flatMap((m) => [D.summary[m].receivables_outstanding, D.summary[m].payables_outstanding]), 1);
    const wcH = Math.max(190, 22 + months.length * 52);
    let w = '<svg viewBox="0 0 430 ' + wcH + '" role="img" aria-label="Gross receivables vs payables by month">';
    months.forEach((m, i) => {
      const s = D.summary[m]; const baseY = 16 + i * 52; const active = m === sel;
      const arW = (s.receivables_outstanding / maxW) * 225, apW = (s.payables_outstanding / maxW) * 225;
      if (active) w += '<rect x="0" y="' + (baseY - 6) + '" width="430" height="46" fill="#f4f8ff" rx="4"/>';
      w += '<g opacity="' + (active ? "1" : "0.74") + '">';
      w += '<text x="4" y="' + (baseY + 11) + '" font-size="11.5" font-weight="' + (active ? "700" : "500") + '" fill="#243b53">' + m + '</text>';
      w += '<rect x="62" y="' + baseY + '" width="' + arW + '" height="14" fill="#1f6feb" rx="2"><title>AR ₹' + inr(s.receivables_outstanding) + '</title></rect>';
      w += '<text x="' + (67 + arW) + '" y="' + (baseY + 11.5) + '" font-size="11.5" font-weight="' + (active ? "650" : "500") + '" fill="#102a43">' + cr(s.receivables_outstanding) + '</text>';
      w += '<rect x="62" y="' + (baseY + 18) + '" width="' + apW + '" height="14" fill="#7c5cbf" rx="2"><title>AP ₹' + inr(s.payables_outstanding) + '</title></rect>';
      w += '<text x="' + (67 + apW) + '" y="' + (baseY + 29.5) + '" font-size="11.5" font-weight="' + (active ? "650" : "500") + '" fill="#3b2a63">' + cr(s.payables_outstanding) + '</text>';
      w += '</g>';
    });
    w += "</svg>";
    document.getElementById("wcChart").innerHTML = w +
      '<div class="legend"><span><i class="dot" style="background:#1f6feb"></i>Receivables (gross)</span><span><i class="dot" style="background:#7c5cbf"></i>Payables (gross)</span></div>';
  }

  function renderVendors(m) {
    const list = D.summary[m].top_5_vendors || [];
    const max = list.length ? list[0].net_amount : 1;
    const topSum = list.reduce((a, v) => a + (Number(v.net_amount) || 0), 0);
    const exp = Number(D.summary[m].expenses) || 0;
    const share = exp > 0 && list.length
      ? '<p class="small muted" style="margin-top:10px">Top ' + list.length + ' = <b>' + ((topSum / exp) * 100).toFixed(1) + '%</b> of ' + m + ' net purchases (₹' + inr(topSum) + ' ex-GST).</p>'
      : "";
    document.getElementById("topVendors").innerHTML = (list.length ?
      '<table><thead><tr><th>#</th><th>Vendor (SAP)</th><th class="num">Net purchase (₹)</th></tr></thead><tbody>' +
      list.map((v, i) => '<tr><td>' + (i + 1) + '</td><td>' + esc(v.vendor) +
        '<div class="bar-track" style="margin-top:4px"><div class="bar-fill" style="width:' + ((v.net_amount / max) * 100).toFixed(1) + '%"></div></div></td>' +
        '<td class="num">' + inr(v.net_amount) + '</td></tr>').join("") + "</tbody></table>"
      : '<p class="muted">No purchase invoices posted this month.</p>') + share;
  }

  function renderWCSummary(m) {
    const idx = months.indexOf(m);
    const s = D.summary[m]; const netWC = s.receivables_outstanding - s.payables_outstanding;
    let momLine = "";
    if (idx > 0) {
      const pm = months[idx - 1], p = D.summary[pm];
      const a61 = ((((D.audit[m] || {}).ar || {}).ageing || {})["61-90"] || 0);
      const p61 = ((((D.audit[pm] || {}).ar || {}).ageing || {})["61-90"] || 0);
      momLine = '<div class="small muted" style="margin-top:4px">MoM vs ' + pm + ': AR ' + signedShort(s.receivables_outstanding - p.receivables_outstanding) +
        ' · revenue ' + signedShort(s.revenue - p.revenue) +
        ((a61 > 0 || p61 > 0) ? ' · 61–90d AR ' + signedShort(a61 - p61) : '') + '</div>';
    }
    document.getElementById("wcSummary").innerHTML =
      '<div class="small">Net AR − AP (' + m + '): <b>₹' + inr(netWC) + '</b> · ' +
      (netWC > 0 ? "More cash is locked in customer collections than owed to vendors." : "Vendor dues exceed open customer bills.") + '</div>' + momLine;
  }

  function renderBRS(m) {
    const brs = (D.audit[m] || {}).brs;
    if (!brs || !brs.bridge) { document.getElementById("brsBox").innerHTML = '<p class="muted">No BRS available.</p>'; return; }
    let h = '<table><tbody>' +
      '<tr><td>Tally bank-book opening</td><td class="num">' + ((brs.book_opening_paise ?? 0) < 0 ? '-₹' + inr(-brs.book_opening_paise / 100) : '₹' + inr((brs.book_opening_paise ?? 0) / 100)) + '</td></tr>' +
      '<tr><td>Raw Tally movement in ' + m + ' (as booked)</td><td class="num">' + (brs.book_movement_paise >= 0 ? "+₹" : "−₹") + inr(Math.abs(brs.book_movement_paise) / 100) + '</td></tr>' +
      '<tr class="total"><td>Tally book closing balance</td><td class="num">₹' + inr(brs.book_closing) + '</td></tr>';
    if (!brs.bridge.length) h += '<tr><td class="muted">No open reconciling items</td><td class="num">0.00</td></tr>';
    brs.bridge.forEach((b) => {
      h += '<tr><td>' + esc(b.label) + ' <span class="muted">(' + b.count + ')</span></td><td class="num ' + (b.adjustment_paise < 0 ? "down" : "up") + '">' + esc(b.formatted) + '</td></tr>';
    });
    h += '<tr class="total"><td>Computed bank balance</td><td class="num">₹' + inr(brs.computed_bank_closing) + '</td></tr>' +
         '<tr><td>Statement closing balance</td><td class="num">₹' + inr(brs.actual_bank_closing) + '</td></tr>' +
         '<tr><td><b>Unexplained difference</b></td><td class="num"><span class="' + ((brs.difference_paise ?? 0) === 0 ? 'ok-pill' : 'warn-pill') + '">' + ((brs.difference_paise ?? 0) < 0 ? '-₹' + inr(-brs.difference_paise / 100) : '₹' + inr((brs.difference_paise ?? 0) / 100)) + '</span></td></tr></tbody></table>';
    if (brs.lines && brs.lines.length) {
      h += '<details><summary>Show all ' + brs.lines.length + ' reconciling line items</summary><div style="max-height:240px;overflow:auto;margin-top:6px"><table><thead><tr><th>Ref</th><th>Item</th><th class="num">Adj (₹)</th></tr></thead><tbody>' +
        brs.lines.map((l) => '<tr><td class="mono">' + esc(l.ref) + '</td><td>' + esc(l.label) + '</td><td class="num">' + esc(l.formatted) + '</td></tr>').join("") +
        "</tbody></table></div></details>";
    }
    document.getElementById("brsBox").innerHTML = h;
  }

  function ageBlock(title, blk, cls) {
    if (!blk) return "<h3>" + title + "</h3><p class='muted small'>No open items.</p>";
    const max = Math.max(...Object.values(blk.ageing), 1);
    const buckets = ["0-30", "31-60", "61-90", "90+"];
    return "<h3>" + title + ' · <span class="muted">' + blk.count + " open · overdue ₹" + inr(blk.overdue_gross) + "</span></h3>" +
      buckets.map((b) => {
        const v = blk.ageing[b] || 0;
        const pct = v > 0 ? Math.max(1.2, (v / max) * 100) : 0; // keep tiny non-zero buckets visible; label is exact
        return '<div class="bar-row"><span class="bl">' + b + "d</span><div class=\"bar-track\"><div class=\"bar-fill " + cls + '" style="width:' + pct.toFixed(1) + '%"></div></div><span class="bv">₹' + inr(v) + "</span></div>";
      }).join("");
  }

  function topOpenTable(title, rows, who) {
    const top = (rows || []).slice(0, 6);
    if (!top.length) return "";
    return "<details><summary>" + title + " (top " + top.length + ")</summary><table style='margin-top:6px'><thead><tr><th>Ref</th><th>" + who + "</th><th>Due</th><th class='num'>Gross (₹)</th><th class='num'>Age</th></tr></thead><tbody>" +
      top.map((t) => "<tr><td class='mono'>" + esc(t.ref) + "</td><td>" + esc(t.party) + "</td><td>" + esc(t.due) + (t.overdue ? " ⚠" : "") + "</td><td class='num'>" + esc(t.gross_fmt) + "</td><td class='num'>" + t.age + "d</td></tr>").join("") +
      "</tbody></table></details>";
  }

  function renderAgeing(m) {
    const au = D.audit[m] || {};
    const h = ageBlock("Receivables", au.ar, "") + ageBlock("Payables", au.ap, "ap") +
      topOpenTable("Largest open receivables", (au.ar || {}).top, "Customer") +
      topOpenTable("Largest open payables", (au.ap || {}).top, "Vendor") +
      "<p class='small muted' style='margin-top:8px'>Full open AR/AP list with paid-so-far: <span class='mono'>open_items.csv</span></p>";
    document.getElementById("ageingBox").innerHTML = h;
  }

  function renderExceptions() {
    const m = monthSel.value;
    const mMode = document.getElementById("excMonthSel").value;
    const tMode = document.getElementById("excTypeSel").value;
    const q = document.getElementById("excSearch").value.trim().toLowerCase();
    const list = D.exceptions.filter((e) =>
      (mMode === "all" || e.month === m) &&
      (tMode === "all" || e.exception_type === tMode) &&
      (!q || (e.record_id + " " + e.party + " " + e.note + " " + e.source).toLowerCase().includes(q))
    );
    document.getElementById("excCount").textContent = list.length + " of " + D.exceptions.length + " shown";
    document.getElementById("excBody").innerHTML = list.length ? list.map((e) =>
      "<tr><td class='mono'>" + esc(e.month) + "<br><span class='muted'>" + esc(e.date) + "</span></td>" +
      "<td><span class='muted'>" + esc(e.source) + "</span> · <span class='mono'>" + esc(e.record_id) + "</span></td>" +
      "<td><span class='badge b-" + esc(e.exception_type) + "'>" + esc(e.exception_type) + "</span></td>" +
      "<td>" + esc(e.party) + "</td><td class='num'>" + esc(e.amount_fmt) + "</td><td>" + esc(e.note) + "</td></tr>"
    ).join("") : "<tr><td colspan='6' class='muted'>No exceptions match this filter.</td></tr>";
  }

  // Build connected trails from matches.csv so any record shows its full SAP-Tally-Bank chain.
  const adj = {};
  Object.keys(D.records).forEach((k) => { adj[k] = []; });
  D.links.forEach((l) => {
    const a = l.ls + ":" + l.li, b = l.rs + ":" + l.ri;
    if (adj[a]) adj[a].push({to: b, link: l});
    if (adj[b]) adj[b].push({to: a, link: l});
  });
  function component(seed) {
    const seen = new Set([seed]); const stack = [seed]; const links = new Map();
    while (stack.length) {
      const u = stack.pop();
      (adj[u] || []).forEach(({to, link}) => {
        links.set(link.ls + ":" + link.li + ">" + link.rs + ":" + link.ri, link);
        if (!seen.has(to)) { seen.add(to); stack.push(to); }
      });
    }
    return {nodes: [...seen], links: [...links.values()]};
  }
  function nodeHTML(key) {
    const r = D.records[key]; if (!r) return "";
    const ex = D.exc_by_rec[key];
    return '<div class="node"><div class="muted">' + key.split(":")[0].toUpperCase() + " · " + esc(r.date) + '</div>' +
      "<b class='mono'>" + esc(r.id) + "</b> · ₹" + esc(r.amount_fmt) +
      (ex ? ' <span class="badge b-' + esc(ex.type) + '">' + esc(ex.type) + "</span>" : "") +
      '<div>' + esc(r.party) + '</div><div class="why">' + esc(r.label) + "</div>" +
      (ex ? '<div class="why"><b>Note:</b> ' + esc(ex.note) + "</div>" : "") + "</div>";
  }
  function renderTrace() {
    const q = document.getElementById("traceSearch").value.trim().toLowerCase();
    const box = document.getElementById("traceResults");
    if (q.length < 2) {
      document.getElementById("traceCount").textContent = "";
      box.innerHTML = '<p class="small muted">Enter at least 2 characters to look up a trail and the exact rule that linked it.</p>';
      return;
    }
    const hits = Object.keys(D.records).filter((k) => D.records[k].search.includes(q) || k.toLowerCase().includes(q));
    const seenComp = new Set(); const comps = [];
    hits.forEach((k) => {
      if (seenComp.has(k)) return;
      const c = component(k);
      c.nodes.forEach((n) => seenComp.add(n));
      if (!c.nodes.some((n) => D.exc_by_rec[n]) && c.links.length === 0 && !hits.includes(k)) return;
      comps.push({seed: k, ...c});
    });
    const total = comps.length;
    const show = comps.slice(0, 12);
    document.getElementById("traceCount").textContent = total + " trail(s) found" + (total > 12 ? " · showing first 12" : "");
    box.innerHTML = show.length ? show.map((c) => {
      const order = {sap: 0, tally: 1, bank: 2};
      const nodes = c.nodes.sort((a, b) => order[a.split(":")[0]] - order[b.split(":")[0]] || D.records[a].date.localeCompare(D.records[b].date));
      const linkRows = c.links.map((l) => "<div class='small' style='margin-top:4px'><span class='badge b-" + esc(l.mt) + "'>" + esc(l.mt) + " " + esc(l.conf) + "</span> " +
        "<span class='mono'>" + esc(l.li) + " ↔ " + esc(l.ri) + "</span> · " + esc(l.why) + " <span class='muted'>(" + esc(l.mid) + ")</span></div>").join("");
      return '<div class="trace-item"><div class="chain">' + nodes.map(nodeHTML).join("") + "</div>" + (linkRows || '<div class="small muted" style="margin-top:4px">No links; see exception above.</div>') + "</div>";
    }).join("") : "<p class='small muted'>No record matches '" + esc(q) + "'.</p>";
  }

  function renderAll() {
    const m = monthSel.value;
    renderKPIs(m); renderTrend(m); renderVendors(m); renderWCSummary(m); renderBRS(m); renderAgeing(m); renderExceptions();
  }
  monthSel.addEventListener("change", renderAll);
  ["excMonthSel", "excTypeSel", "excSearch"].forEach((id) => document.getElementById(id).addEventListener("input", renderExceptions));
  document.getElementById("traceSearch").addEventListener("input", renderTrace);
  document.getElementById("footerLine").textContent =
    "Generated by run (Python stdlib + SQLite) · Dashboard reads exported mis_summary.json / matches.csv / exceptions.csv · " +
    "Supplementary audit files: brs.csv, open_items.csv, run_report.json · SHA-256 prefixes: " +
    Object.entries(D.ingest).map(([k, v]) => k + ":" + v.sha256).join(" · ");
  renderAll();
})();
</script>
</body>
</html>
"""
