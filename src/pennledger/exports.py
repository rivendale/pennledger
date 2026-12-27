"""Formula-injection-safe CSV + Schedule C CPA-prep Markdown and PDF exporters."""

from __future__ import annotations

import csv
import io
import re
import textwrap
from pathlib import Path
from typing import Any

import fitz

from localscribe.pdf_engine import FITZ_LOCK, pdf_safe_text
from pennledger.analytics import threshold_1099_cents
from pennledger.mercury_client import format_cents

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _inline_md(value: Any) -> str:
    """Collapse newlines and neutralize Markdown/HTML delimiters in untrusted vendor text."""
    collapsed = re.sub(r"\s+", " ", str(value or "")).strip()
    return (
        collapsed.replace("\\", "\\\\")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "\\|")
        .replace("*", "")
        .replace("`", "")
        .replace("[", "(")
        .replace("]", ")")
    )


def csv_safe_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection even when preceded by any Unicode whitespace."""
    s = "" if value is None else str(value)
    stripped = s.lstrip()
    if s.startswith(_FORMULA_PREFIXES) or (stripped and stripped[0] in _FORMULA_PREFIXES):
        return "'" + s
    return s


def _numeric_usd(cents: int) -> str:
    """Format signed integer cents strictly as an unescaped numeric USD string (never float math)."""
    amt = int(cents)
    sign = "-" if amt < 0 else ""
    whole, frac = divmod(abs(amt), 100)
    return f"{sign}{whole}.{frac:02d}"


def export_transactions_csv(transactions: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Posted Date",
        "Counterparty",
        "Description",
        "Amount (USD)",
        "Amount (Cents)",
        "Status",
        "Payment Method",
        "Category",
        "Schedule C Line",
        "Deductible %",
        "1099-NEC Eligible",
        "Transfer",
        "Owner Equity",
        "Source",
        "Notes",
    ])
    for tx in transactions:
        amt = int(tx.get("amount_cents") or 0)
        writer.writerow([
            csv_safe_cell(tx.get("posted_at", "")),
            csv_safe_cell(tx.get("counterparty", "")),
            csv_safe_cell(tx.get("description", "")),
            _numeric_usd(amt),  # Numeric column built from ints so spreadsheets sum expenses properly.
            amt,
            csv_safe_cell(tx.get("status", "")),
            csv_safe_cell(tx.get("payment_method", "")),
            csv_safe_cell(tx.get("category", "")),
            csv_safe_cell(tx.get("schedule_c_line", "")),
            int(tx.get("deductible_pct", 100)),
            "Yes" if tx.get("contractor_1099_eligible") else "No",
            "Yes" if tx.get("is_transfer") else "No",
            "Yes" if tx.get("is_owner_draw") else "No",
            csv_safe_cell(tx.get("source", "")),
            csv_safe_cell(tx.get("notes", "")),
        ])
    return buf.getvalue()


def build_cpa_markdown(
    *,
    year: int | None,
    pnl: dict[str, Any],
    tax: dict[str, Any],
    watch_1099: list[dict[str, Any]],
) -> str:
    yr_label = str(year) if year else "All Years"
    limit_cents = threshold_1099_cents(year)
    limit_label = format_cents(limit_cents) if year is not None else ""
    lines: list[str] = [
        f"# PennLedger — CPA-Prep & Schedule C Summary ({yr_label})",
        "",
        "> **Non-Advisory Notice:** Generated locally by PennLedger (Pennview Labs) ",
        "> for bookkeeping organization only. This report is **not** tax, legal, or CPA advice. Review every ",
        "> category, deduction, 1099-NEC determination, and estimated payment with your CPA prior to filing.",
        "",
        "## 1. Profit & Loss Summary (Settled Transactions Only)",
        f"- **Gross Income:** {format_cents(pnl['income_cents'])}",
        f"- **Gross Expenses (net of refunds):** {format_cents(pnl['gross_expense_cents'])}",
        f"- **Deductible Expenses (incl. federal 50% meals limit):** {format_cents(pnl['deductible_expense_cents'])}",
        f"- **Estimated Net Profit:** **{format_cents(pnl['net_profit_cents'])}**",
        f"- **Non-deductible Meals Adjustment (50%):** {format_cents(pnl['meals_non_deductible_cents'])}",
        f"- **Excluded Internal Transfers (net):** {format_cents(pnl['excluded_transfers_cents'])}",
        f"- **Excluded Non-Settled Rows (failed/cancelled/reversed):** {pnl.get('excluded_non_settled_count', 0)}",
        f"- **Excluded Pending Rows:** {pnl.get('pending_count', 0)}",
        f"- **Owner Draws (excluded equity):** {format_cents(pnl['owner_draws_cents'])}",
        f"- **Owner Contributions (excluded equity):** {format_cents(pnl['owner_contributions_cents'])}",
        f"- **Uncategorized Transactions:** {pnl['uncategorized_count']}",
        "",
        "## 2. Category Breakdown (Schedule C Mapping)",
    ]
    if not pnl["by_category"]:
        lines.append("- No transactions recorded for this period.")
    for c in pnl["by_category"]:
        line_ref = f" [{_inline_md(c['schedule_c_line'])}]" if c["schedule_c_line"] else ""
        lines.append(
            f"- **{_inline_md(c['category'])}**{line_ref}: gross {format_cents(c['gross_cents'])}, "
            f"deductible {format_cents(c['deductible_cents'])} ({c['tx_count']} tx)"
        )

    st_label = _inline_md(tax.get("state_label") or "PA")
    st_rate = str(tax.get("state_rate", tax.get("pa_rate", "0.0307")))
    try:
        from decimal import Decimal
        st_dec = Decimal(st_rate)
        s_pct = format((st_dec * Decimal(100)).normalize(), "f")
        if "." in s_pct:
            s_pct = s_pct.rstrip("0").rstrip(".")
        st_pct_str = f"{s_pct}%"
    except Exception:
        st_dec = None
        st_pct_str = f"{st_rate}"
    st_cents = tax.get("state_tax_cents", tax["pa_tax_cents"])
    if st_dec == 0:
        state_line = f"- **No State Income Tax ({st_pct_str}):** {format_cents(st_cents)}"
    elif st_label == "PA" and st_rate == "0.0307":
        state_line = f"- **PA Personal Income Tax (flat 3.07%):** {format_cents(st_cents)}"
    else:
        state_line = f"- **{st_label} Income Tax ({st_pct_str}):** {format_cents(st_cents)}"

    lines.extend([
        "",
        "## 3. Quarterly Estimated Tax Planning (Schedule C)",
        f"- **Self-Employment Tax (92.35% × 15.3%, SS capped):** {format_cents(tax['se_tax_cents'])}",
        f"- **50% SE Tax Deduction:** {format_cents(tax['se_half_deduction_cents'])}",
        f"- **Federal Income Tax ({tax['federal_effective_rate']} effective):** {format_cents(tax['federal_tax_cents'])}",
        state_line,
        f"- **Annual Estimated Total:** **{format_cents(tax['total_annual_estimated_tax_cents'])}**",
        f"- **Quarterly Payment Estimate (÷ 4):** **{format_cents(tax['quarterly_estimated_payment_cents'])}**",
        f"- *Note:* {tax['note']}",
        "",
        "## 4. Form 1099-NEC Watchlist (Settled Non-Card Payouts)" if year is None else f"## 4. Form 1099-NEC Watchlist (Settled Non-Card Payouts >= {limit_label})",
        (
            "> Per-year federal thresholds applied: $600 for 2025 & earlier, $2,000 for 2026+ (inflation-indexed thereafter). Verify state 1099-NEC filing rules with your CPA."
            if year is None
            else f"> Federal threshold is {limit_label} for {yr_label} ($600 pre-2026, $2,000 for 2026+; verify inflation updates and state rules with your CPA)."
        ),
        "",
    ])
    if not watch_1099:
        lines.append("- No settled non-card contractor-eligible payouts recorded.")
    for row in watch_1099:
        row_limit = format_cents(int(row.get("threshold_cents", limit_cents)))
        yr_tag = f" ({row['year']})" if row.get("year") else ""
        flag = f"FLAG >= {row_limit}" if row["threshold_reached"] else f"Below {row_limit}"
        lines.append(
            f"- **{_inline_md(row['vendor'])}{yr_tag}**: {format_cents(row['total_paid_cents'])} ({row['tx_count']} tx, "
            f"methods: {', '.join(_inline_md(m) for m in row['methods'])}) — **{flag}**"
        )
    return "\n".join(lines) + "\n"


def build_cpa_pdf(
    *,
    year: int | None,
    pnl: dict[str, Any],
    tax: dict[str, Any],
    watch_1099: list[dict[str, Any]],
    out_path: Path,
) -> Path:
    md = build_cpa_markdown(year=year, pnl=pnl, tax=tax, watch_1099=watch_1099)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    letter_w, letter_h = 612.0, 792.0
    margin = 48.0
    with FITZ_LOCK:
        pdf = fitz.open()
        try:
            page = pdf.new_page(width=letter_w, height=letter_h)
            y = margin
            for raw_line in md.splitlines():
                fontname = "helv"
                fontsize = 10.0
                color = (0.1, 0.12, 0.16)
                line = raw_line
                if raw_line.startswith("# "):
                    line = raw_line[2:]
                    fontname, fontsize, color = "hebo", 15.0, (0.06, 0.16, 0.30)
                    y += 4.0
                elif raw_line.startswith("## "):
                    line = raw_line[3:]
                    fontname, fontsize, color = "hebo", 12.0, (0.10, 0.24, 0.42)
                    y += 8.0
                elif raw_line.startswith("> "):
                    line = raw_line[2:]
                    fontsize = 9.0
                    color = (0.45, 0.28, 0.08)
                line = pdf_safe_text(line.replace("**", "").replace("`", ""))
                wrapped = textwrap.wrap(line, width=88 if fontsize <= 10.5 else 68) or [""]
                for wl in wrapped:
                    if y > letter_h - margin:
                        page = pdf.new_page(width=letter_w, height=letter_h)
                        y = margin
                    page.insert_text(fitz.Point(margin, y), wl, fontsize=fontsize, fontname=fontname, color=color)
                    y += fontsize * 1.38
            pdf.set_metadata(
                {
                    "title": pdf_safe_text(f"PennLedger CPA-Prep Summary ({year or 'All Years'})"),
                    "producer": "PennLedger Local (PyMuPDF)",
                }
            )
            pdf.save(out_path, deflate=True, garbage=3)
        finally:
            pdf.close()
    return out_path
