"""Deterministic integer-cent & Decimal bookkeeping analytics (P&L, Runway, PA Tax, 1099-NEC)."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import re
from typing import Any

# 2026 Social Security wage base ceiling (note: single-year planning estimate).
DEFAULT_SS_WAGE_BASE_CENTS = 184_500_00
PA_FLAT_INCOME_TAX_RATE = Decimal("0.0307")
SE_NET_EARNINGS_FACTOR = Decimal("0.9235")
SE_SS_RATE = Decimal("0.124")
SE_MEDICARE_RATE = Decimal("0.029")
SE_MIN_NET_EARNINGS_CENTS = 40_000  # IRS Schedule SE $400 net-earnings floor

# Card networks report via Form 1099-K rather than 1099-NEC.
# Bare "debit"/"credit" direction tokens are intentionally excluded so ACH/bank payouts stay visible.
_CARD_METHODS = frozenset({"card", "creditcard", "debitcard", "stripe", "paypalcard"})
_EXCLUDED_STATUSES = frozenset({"failed", "cancelled", "canceled", "blocked", "reversed", "declined"})


def is_card_payment(payment_method: str) -> bool:
    """Detect Mercury API/CSV card payment strings (e.g. debitCardTransaction, Debit Card 1234)."""
    m = str(payment_method or "").lower().replace("_", "").replace("-", "").replace(" ", "")
    return m in _CARD_METHODS or "creditcard" in m or "debitcard" in m or m.endswith("card")


_THRESHOLD_BY_YEAR: dict[int, int] = {
    2026: 200_000,  # $2,000.00 (inflation-indexed for subsequent years)
}


def threshold_1099_cents(year: int | None) -> int:
    """Year-aware federal 1099-NEC threshold ($600 pre-2026, $2,000 for 2026+; verify inflation updates)."""
    if year is not None and int(year) < 2026:
        return 60_000
    if year is not None and int(year) in _THRESHOLD_BY_YEAR:
        return _THRESHOLD_BY_YEAR[int(year)]
    return 200_000


def _round_cents(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _parse_iso_date(raw: str) -> date | None:
    try:
        return date.fromisoformat((raw or "")[:10])
    except ValueError:
        return None


def compute_pnl(transactions: list[dict[str, Any]], *, year: int | None = None) -> dict[str, Any]:
    """Compute monthly and YTD P&L strictly from integer cents (settled only, refunds as contra-expense)."""
    income_cents = 0
    gross_expense_cents = 0
    deductible_expense_cents = 0
    excluded_transfers_cents = 0
    excluded_non_settled_count = 0
    pending_count = 0
    owner_draws_cents = 0
    owner_contrib_cents = 0
    uncategorized_count = 0

    by_category: dict[str, dict[str, Any]] = {}
    monthly: dict[str, dict[str, int]] = defaultdict(
        lambda: {"income_cents": 0, "gross_expense_cents": 0, "deductible_expense_cents": 0}
    )
    meals_non_deductible_cents = 0

    for tx in transactions:
        pdate = _parse_iso_date(tx.get("posted_at", ""))
        if year is not None and (pdate is None or pdate.year != year):
            continue
        status = str(tx.get("status") or "posted").strip().lower()
        if status in _EXCLUDED_STATUSES:
            excluded_non_settled_count += 1
            continue
        if status == "pending":
            pending_count += 1
            continue

        amt = int(tx.get("amount_cents") or 0)
        cat = str(tx.get("category") or "Uncategorized").strip() or "Uncategorized"
        sched_line = str(tx.get("schedule_c_line") or "")
        if cat == "Uncategorized":
            uncategorized_count += 1
        if tx.get("is_transfer"):
            excluded_transfers_cents += amt
            continue
        if tx.get("is_owner_draw"):
            if amt < 0:
                owner_draws_cents += abs(amt)
            else:
                owner_contrib_cents += amt
            continue

        month_key = pdate.strftime("%Y-%m") if pdate else "unknown"
        ded_pct = max(0, min(100, int(tx.get("deductible_pct", 100))))
        is_expense_cat = sched_line.startswith("Part II")
        is_income_cat = sched_line.startswith("Part I,") or sched_line == "Part I"

        entry = by_category.setdefault(
            cat,
            {
                "category": cat,
                "schedule_c_line": sched_line,
                "gross_cents": 0,
                "deductible_cents": 0,
                "tx_count": 0,
                "kind": "expense" if (is_expense_cat or (amt < 0 and not is_income_cat)) else "income",
            },
        )
        entry["tx_count"] += 1

        if amt > 0 and is_expense_cat:
            # Contra-expense / refund reduces expense in its category rather than inflating gross income.
            ded_amt = _round_cents(Decimal(amt) * Decimal(ded_pct) / Decimal(100))
            if ded_pct < 100 and "meal" in cat.lower():
                meals_non_deductible_cents -= amt - ded_amt
            gross_expense_cents -= amt
            deductible_expense_cents -= ded_amt
            entry["gross_cents"] += amt
            entry["deductible_cents"] += ded_amt
            monthly[month_key]["gross_expense_cents"] -= amt
            monthly[month_key]["deductible_expense_cents"] -= ded_amt
        elif amt < 0 and is_income_cat:
            # Client refund reduces gross receipts rather than inflating expenses.
            income_cents -= abs(amt)
            entry["gross_cents"] -= abs(amt)
            entry["deductible_cents"] -= abs(amt)
            monthly[month_key]["income_cents"] -= abs(amt)
        elif amt >= 0:
            income_cents += amt
            entry["gross_cents"] += amt
            entry["deductible_cents"] += amt
            monthly[month_key]["income_cents"] += amt
        else:
            abs_amt = abs(amt)
            ded_amt = _round_cents(Decimal(abs_amt) * Decimal(ded_pct) / Decimal(100))
            if ded_pct < 100 and "meal" in cat.lower():
                meals_non_deductible_cents += abs_amt - ded_amt
            gross_expense_cents += abs_amt
            deductible_expense_cents += ded_amt
            entry["gross_cents"] -= abs_amt
            entry["deductible_cents"] -= ded_amt
            monthly[month_key]["gross_expense_cents"] += abs_amt
            monthly[month_key]["deductible_expense_cents"] += ded_amt

    net_profit_cents = income_cents - deductible_expense_cents
    months_out = [
        {
            "month": mk,
            "income_cents": vals["income_cents"],
            "gross_expense_cents": vals["gross_expense_cents"],
            "expense_cents": vals["deductible_expense_cents"],
            "net_cents": vals["income_cents"] - vals["deductible_expense_cents"],
        }
        for mk, vals in sorted(monthly.items())
    ]

    return {
        "year": year,
        "income_cents": income_cents,
        "gross_expense_cents": gross_expense_cents,
        "deductible_expense_cents": deductible_expense_cents,
        "meals_non_deductible_cents": meals_non_deductible_cents,
        "net_profit_cents": net_profit_cents,
        "excluded_transfers_cents": excluded_transfers_cents,
        "excluded_non_settled_count": excluded_non_settled_count,
        "pending_count": pending_count,
        "owner_draws_cents": owner_draws_cents,
        "owner_contributions_cents": owner_contrib_cents,
        "uncategorized_count": uncategorized_count,
        "by_category": sorted(by_category.values(), key=lambda c: (c["kind"] != "income", c["deductible_cents"])),
        "monthly": months_out,
    }


def compute_cash_runway(
    accounts: list[dict[str, Any]],
    pnl_monthly: list[dict[str, Any]],
) -> dict[str, Any]:
    """Calculate total cash balance, average monthly gross cash burn/surplus, and runway months."""
    total_cash_cents = sum(int(a.get("current_balance_cents") or 0) for a in accounts)
    recent = [m for m in pnl_monthly if m["month"] != "unknown"][-3:]
    if not recent:
        return {
            "total_cash_cents": total_cash_cents,
            "avg_monthly_income_cents": 0,
            "avg_monthly_expense_cents": 0,
            "avg_monthly_net_cents": 0,
            "runway_months": None,
            "profitable": total_cash_cents >= 0,
            "months_sampled": 0,
        }
    n = Decimal(len(recent))
    avg_inc = _round_cents(Decimal(sum(m["income_cents"] for m in recent)) / n)
    # Use real gross cash expense (not 50%-deductible meals) for accurate cash runway.
    avg_exp = _round_cents(Decimal(sum(m.get("gross_expense_cents", m["expense_cents"]) for m in recent)) / n)
    avg_net = avg_inc - avg_exp
    if avg_net < 0:
        runway = float((Decimal(max(0, total_cash_cents)) / Decimal(abs(avg_net))).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
    else:
        runway = None
    return {
        "total_cash_cents": total_cash_cents,
        "avg_monthly_income_cents": avg_inc,
        "avg_monthly_expense_cents": avg_exp,
        "avg_monthly_net_cents": avg_net,
        "runway_months": runway,
        "profitable": avg_net >= 0,
        "months_sampled": len(recent),
    }


def _fmt_pct(rate: Decimal) -> str:
    """Format a decimal rate (e.g., 0.10 -> '10%', 0.0307 -> '3.07%') without scientific notation."""
    s = format((rate * Decimal(100)).normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return f"{s}%"


def _clean_label(raw: str) -> str:
    return re.sub(r"[\s`*<>\[\]]+", " ", str(raw or "")).strip()[:32]


def _parse_rate(raw: str, *, field: str, lo: Decimal, hi: Decimal) -> Decimal:
    try:
        val = Decimal(str(raw).strip())
    except Exception as exc:
        raise ValueError(f"Invalid {field} {raw!r}; expected a decimal between {lo} and {hi}.") from exc
    if not val.is_finite() or val < lo or val > hi:
        raise ValueError(f"{field} {raw!r} must be between {lo} and {hi}.")
    return val


def estimate_quarterly_taxes(
    net_profit_cents: int,
    *,
    federal_effective_rate: str = "0.22",
    state_tax_rate: str = "0.0307",
    state_label: str = "",
    ss_wage_base_cents: int = DEFAULT_SS_WAGE_BASE_CENTS,
    year: int | None = None,
) -> dict[str, Any]:
    """Deterministic SE + Federal + configurable State tax estimate (Schedule C).

    Planning estimate only — excludes W-2 wage SS offsets, QBI (§199A), 0.9% Additional Medicare Tax,
    local EIT, spouse income, credits, and state-specific meals/deduction rules.
    """
    net = max(0, int(net_profit_cents))
    fed_rate = _parse_rate(federal_effective_rate, field="federal_effective_rate", lo=Decimal("0"), hi=Decimal("0.50"))
    st_rate = _parse_rate(state_tax_rate, field="state_tax_rate", lo=Decimal("0"), hi=Decimal("0.15"))
    clean_state_label = _clean_label(state_label)
    if not clean_state_label:
        clean_state_label = "PA" if st_rate == PA_FLAT_INCOME_TAX_RATE else ("No State" if st_rate == 0 else "State")

    se_raw = Decimal(net) * SE_NET_EARNINGS_FACTOR
    se_base = se_raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if se_raw < SE_MIN_NET_EARNINGS_CENTS:
        se_tax_cents = 0
        se_half_deduction_cents = 0
    else:
        ss_taxable = min(se_base, Decimal(max(0, ss_wage_base_cents)))
        ss_tax = ss_taxable * SE_SS_RATE
        medicare_tax = se_base * SE_MEDICARE_RATE
        se_tax_cents = _round_cents(ss_tax + medicare_tax)
        se_half_deduction_cents = _round_cents(Decimal(se_tax_cents) / Decimal(2))

    fed_taxable_cents = max(0, net - se_half_deduction_cents)
    fed_tax_cents = _round_cents(Decimal(fed_taxable_cents) * fed_rate)
    state_tax_cents = _round_cents(Decimal(net) * st_rate)
    total_tax_cents = se_tax_cents + fed_tax_cents + state_tax_cents
    quarterly_cents = _round_cents(Decimal(total_tax_cents) / Decimal(4))
    multi_year_warning = year is None
    st_pct = _fmt_pct(st_rate)
    state_desc = "No State Tax (0%)" if st_rate == 0 else f"{clean_state_label} {st_pct} flat rate"

    note = (
        f"Planning estimate only ({state_desc} + SE 15.3% on 92.35% net when >= $400 using 2026 SS cap + user federal rate). "
        "Note: mid-year estimated tax ÷ 4 reflects YTD tax accrual, not annualized full-year profit. "
        "Excludes W-2 SS offsets, 0.9% Additional Medicare Tax, local EIT, QBI (§199A), spouse income, credits, "
        "and state-specific deduction differences (e.g., business meals). Verify with a CPA."
    )
    if multi_year_warning:
        note = "WARNING: 'All Years' pools multiple tax years under one SS wage cap; select a single year for estimates. " + note

    return {
        "year": year,
        "multi_year_warning": multi_year_warning,
        "net_profit_cents": net,
        "se_taxable_base_cents": int(se_base),
        "se_tax_cents": se_tax_cents,
        "se_half_deduction_cents": se_half_deduction_cents,
        "federal_effective_rate": str(fed_rate),
        "federal_taxable_cents": fed_taxable_cents,
        "federal_tax_cents": fed_tax_cents,
        "state_label": clean_state_label,
        "state_rate": str(st_rate),
        "state_tax_cents": state_tax_cents,
        "pa_rate": str(st_rate),
        "pa_tax_cents": state_tax_cents,
        "total_annual_estimated_tax_cents": total_tax_cents,
        "quarterly_estimated_payment_cents": quarterly_cents,
        "note": note,
    }


def compute_1099_nec_watch(transactions: list[dict[str, Any]], *, year: int | None = None) -> list[dict[str, Any]]:
    """Aggregate settled non-card contractor-eligible payouts by (vendor, year) with per-year thresholds."""
    totals: dict[tuple[str, int | None], dict[str, Any]] = {}
    for tx in transactions:
        pdate = _parse_iso_date(tx.get("posted_at", ""))
        tx_year = pdate.year if pdate is not None else None
        if year is not None and tx_year != year:
            continue
        status = str(tx.get("status") or "posted").strip().lower()
        if status in _EXCLUDED_STATUSES or status == "pending":
            continue
        amt = int(tx.get("amount_cents") or 0)
        if amt >= 0 or tx.get("is_transfer") or tx.get("is_owner_draw"):
            continue
        if not tx.get("contractor_1099_eligible"):
            continue
        method = str(tx.get("payment_method") or "").lower()
        if is_card_payment(method):
            continue
        vendor = str(tx.get("counterparty") or "Unknown").strip() or "Unknown"
        row_limit = threshold_1099_cents(tx_year)
        key = (vendor.lower(), tx_year)
        row = totals.setdefault(
            key,
            {
                "vendor": vendor,
                "year": tx_year,
                "total_paid_cents": 0,
                "tx_count": 0,
                "methods": set(),
                "threshold_cents": row_limit,
                "threshold_reached": False,
            },
        )
        row["total_paid_cents"] += abs(amt)
        row["tx_count"] += 1
        row["methods"].add(method or "other")

    out: list[dict[str, Any]] = []
    for row in totals.values():
        row["methods"] = sorted(row["methods"])
        row["threshold_reached"] = row["total_paid_cents"] >= int(row["threshold_cents"])
        out.append(row)
    return sorted(out, key=lambda r: (-(r["year"] or 0), -int(r["total_paid_cents"]), r["vendor"].lower()))


def rank_receipt_matches(
    receipt: dict[str, Any],
    transactions: list[dict[str, Any]],
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Rank candidate bank transactions for a receipt by exact/near integer-cent amount and date proximity."""
    r_cents = receipt.get("amount_cents")
    r_date = _parse_iso_date(str(receipt.get("receipt_date") or ""))
    r_vendor = str(receipt.get("vendor") or "").strip().lower()
    scored: list[tuple[int, dict[str, Any]]] = []

    for tx in transactions:
        amt = int(tx.get("amount_cents") or 0)
        if amt >= 0 or str(tx.get("status") or "").lower() in _EXCLUDED_STATUSES:
            continue
        tx_amt = abs(amt)
        score = 0
        if r_cents is not None and int(r_cents) > 0:
            diff = abs(tx_amt - int(r_cents))
            five_pct = (int(r_cents) * 5) // 100
            if diff == 0:
                score += 60
            elif diff <= 50:
                score += 40
            elif diff <= max(200, five_pct):
                score += 20
        tx_date = _parse_iso_date(str(tx.get("posted_at") or ""))
        if r_date and tx_date:
            days = abs((tx_date - r_date).days)
            if days <= 1:
                score += 30
            elif days <= 5:
                score += 20
            elif days <= 14:
                score += 10
        cp = str(tx.get("counterparty") or "").lower()
        if r_vendor and cp and (r_vendor in cp or cp in r_vendor):
            score += 25
        if score > 0:
            scored.append(
                (
                    score,
                    {
                        "transaction_id": tx["id"],
                        "posted_at": tx["posted_at"],
                        "counterparty": tx["counterparty"],
                        "amount_cents": tx["amount_cents"],
                        "score": score,
                    },
                )
            )
    scored.sort(key=lambda item: (-item[0], item[1]["posted_at"]))
    return [item[1] for item in scored[:limit]]
