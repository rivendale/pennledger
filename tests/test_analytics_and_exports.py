"""Deterministic analytics (P&L, runway, PA 3.07% tax, year-aware 1099-NEC) and safe export tests."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import fitz

from pennledger.analytics import (
    compute_1099_nec_watch,
    compute_cash_runway,
    compute_pnl,
    estimate_quarterly_taxes,
    is_card_payment,
    rank_receipt_matches,
    threshold_1099_cents,
)
from pennledger.exports import build_cpa_markdown, build_cpa_pdf, csv_safe_cell, export_transactions_csv


def test_pnl_refunds_non_settled_tax_1099_and_runway_math() -> None:
    txs = [
        {"id": "1", "posted_at": "2026-01-10", "status": "sent", "amount_cents": 1000000, "counterparty": "Acme Client", "payment_method": "ach", "category": "Income / Client Revenue", "schedule_c_line": "Part I, Line 1", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": False},
        # Client refund reduces gross receipts rather than inflating expenses (S3)
        {"id": "1r", "posted_at": "2026-01-11", "status": "sent", "amount_cents": -50000, "counterparty": "Acme Client", "payment_method": "ach", "category": "Income / Client Revenue", "schedule_c_line": "Part I, Line 1", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": False},
        {"id": "2", "posted_at": "2026-01-15", "status": "sent", "amount_cents": -10000, "counterparty": "Bistro", "payment_method": "debitCardTransaction", "category": "Business Meals (50%)", "schedule_c_line": "Part II, Line 24b", "deductible_pct": 50, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": False},
        # Meal refund reduces gross & deductible meals expense rather than inflating gross income (S2)
        {"id": "2r", "posted_at": "2026-01-16", "status": "sent", "amount_cents": 2000, "counterparty": "Bistro", "payment_method": "debitCardTransaction", "category": "Business Meals (50%)", "schedule_c_line": "Part II, Line 24b", "deductible_pct": 50, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": False},
        {"id": "3", "posted_at": "2026-01-20", "status": "sent", "amount_cents": -200000, "counterparty": "Owner", "payment_method": "ach", "category": "Owner Draw", "schedule_c_line": "Equity (Excluded)", "deductible_pct": 0, "is_transfer": False, "is_owner_draw": True, "contractor_1099_eligible": False},
        {"id": "4", "posted_at": "2026-01-25", "status": "sent", "amount_cents": -50000, "counterparty": "Savings", "payment_method": "internalTransfer", "category": "Internal Transfer", "schedule_c_line": "Transfer (Excluded)", "deductible_pct": 0, "is_transfer": True, "is_owner_draw": False, "contractor_1099_eligible": False},
        {"id": "5", "posted_at": "2026-02-01", "status": "sent", "amount_cents": -250000, "counterparty": "Jane Freelancer", "payment_method": "ach", "category": "Contractor Services", "schedule_c_line": "Part II, Line 11", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": True},
        # Mercury API card kinds + CSV "Debit Card 1234" excluded (B1)
        {"id": "6", "posted_at": "2026-02-02", "status": "sent", "amount_cents": -90000, "counterparty": "Card Dev A", "payment_method": "creditcardtransaction", "category": "Contractor Services", "schedule_c_line": "Part II, Line 11", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": True},
        {"id": "7", "posted_at": "2026-02-03", "status": "sent", "amount_cents": -90000, "counterparty": "Card Dev B", "payment_method": "debitcard1234", "category": "Contractor Services", "schedule_c_line": "Part II, Line 11", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": True},
        # Non-settled rows excluded (B2) + pending excluded (S1)
        {"id": "8", "posted_at": "2026-02-04", "status": "failed", "amount_cents": -500000, "counterparty": "Failed Pay", "payment_method": "ach", "category": "Contractor Services", "schedule_c_line": "Part II, Line 11", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": True},
        {"id": "9", "posted_at": "2026-02-05", "status": "cancelled", "amount_cents": -100000, "counterparty": "Cancelled Pay", "payment_method": "ach", "category": "Software & Cloud Hosting", "schedule_c_line": "Part II, Line 18", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": False},
        {"id": "10", "posted_at": "2026-02-06", "status": "pending", "amount_cents": -30000, "counterparty": "Pending Pay", "payment_method": "ach", "category": "Software & Cloud Hosting", "schedule_c_line": "Part II, Line 18", "deductible_pct": 100, "is_transfer": False, "is_owner_draw": False, "contractor_1099_eligible": False},
    ]
    assert is_card_payment("debitCardTransaction") and is_card_payment("creditCardTransaction") and is_card_payment("Debit Card 1234")
    assert not is_card_payment("ach") and not is_card_payment("domesticWire")

    pnl = compute_pnl(txs, year=2026)
    assert pnl["income_cents"] == 950000  # Client refund reduced gross receipts ($10k - $500); meal refund did NOT inflate income
    assert pnl["gross_expense_cents"] == 438000  # (100 - 20) + 2500 + 900 + 900 = $4,380.00
    assert pnl["deductible_expense_cents"] == 434000  # Net meal 80 * 50% = 40 + 4300 = $4,340.00
    assert pnl["meals_non_deductible_cents"] == 4000
    assert pnl["net_profit_cents"] == 516000
    assert pnl["excluded_non_settled_count"] == 2
    assert pnl["pending_count"] == 1
    assert pnl["owner_draws_cents"] == 200000
    assert pnl["excluded_transfers_cents"] == -50000

    tax = estimate_quarterly_taxes(pnl["net_profit_cents"], federal_effective_rate="0.22", year=2026)
    assert tax["pa_tax_cents"] == 15841  # $5,160.00 * 3.07% = $158.412 -> $158.41
    assert tax["multi_year_warning"] is False
    assert estimate_quarterly_taxes(100000, year=None)["multi_year_warning"] is True

    # Year-aware 1099-NEC threshold: 2026=$2,000, 2025=$600, All Years groups per (vendor, year) (R2-B3)
    assert threshold_1099_cents(2026) == 200_000
    assert threshold_1099_cents(2025) == 60_000
    watch_2026 = compute_1099_nec_watch(txs, year=2026)
    assert len(watch_2026) == 1 and watch_2026[0]["vendor"] == "Jane Freelancer" and watch_2026[0]["threshold_reached"] is True
    multi_txs = [
        {"id": "p1", "posted_at": "2025-06-01", "status": "sent", "amount_cents": -90000, "counterparty": "Bob", "payment_method": "ach", "contractor_1099_eligible": True},
        {"id": "p2", "posted_at": "2026-06-01", "status": "sent", "amount_cents": -150000, "counterparty": "Bob", "payment_method": "ach", "contractor_1099_eligible": True},
    ]
    watch_all = compute_1099_nec_watch(multi_txs, year=None)
    by_yr = {r["year"]: r for r in watch_all}
    assert by_yr[2025]["threshold_reached"] is True and by_yr[2025]["threshold_cents"] == 60_000
    assert by_yr[2026]["threshold_reached"] is False and by_yr[2026]["threshold_cents"] == 200_000

    # Runway uses real gross cash expense (not 50% deductible meals) (S3)
    runway = compute_cash_runway(
        [{"current_balance_cents": 500000}],
        [{"month": "2026-01", "income_cents": 0, "gross_expense_cents": 100000, "expense_cents": 50000}],
    )
    assert runway["runway_months"] == 5.0

    matches = rank_receipt_matches({"amount_cents": 10000, "receipt_date": "2026-01-15", "vendor": "Bistro"}, txs)
    assert matches[0]["transaction_id"] == "2"


def test_csv_numeric_expenses_unicode_formula_guard_and_cpa_pdf(tmp_path: Path) -> None:
    assert csv_safe_cell('=HYPERLINK("http://x")').startswith("'")
    assert csv_safe_cell("  +cmd").startswith("'")
    assert csv_safe_cell("\n=CMD()").startswith("'")
    assert csv_safe_cell("\u00a0=SUM(1)").startswith("'")
    assert csv_safe_cell("@SUM(A1)").startswith("'")
    assert csv_safe_cell("Cloudflare") == "Cloudflare"

    # Negative Amount (USD) MUST export as unescaped numeric "-12.34" (B3)
    csv_out = export_transactions_csv([
        {"posted_at": "2026-01-01", "counterparty": "=EVIL()", "description": "", "amount_cents": -1234, "status": "sent", "payment_method": "card", "category": "Software & Cloud Hosting", "schedule_c_line": "Part II, Line 18", "deductible_pct": 100, "contractor_1099_eligible": False, "is_transfer": False, "is_owner_draw": False, "source": "csv", "notes": ""},
    ])
    rows = list(csv.reader(io.StringIO(csv_out)))
    assert rows[1][1] == "'=EVIL()"
    assert rows[1][3] == "-12.34"  # Numeric, NOT "'-12.34"

    pnl = compute_pnl([], year=2026)
    tax = estimate_quarterly_taxes(0, year=2026)
    md = build_cpa_markdown(year=2026, pnl=pnl, tax=tax, watch_1099=[])
    assert "Non-Advisory Notice" in md and "PA Personal Income Tax (flat 3.07%)" in md and "$2,000.00" in md
    pdf_path = tmp_path / "cpa.pdf"
    build_cpa_pdf(year=2026, pnl=pnl, tax=tax, watch_1099=[], out_path=pdf_path)
    with fitz.open(pdf_path) as doc:
        assert "PennLedger" in doc.load_page(0).get_text()
