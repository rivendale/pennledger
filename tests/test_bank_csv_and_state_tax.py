"""Tests for multi-bank CSV importer, configurable state tax, launchers, and pre-public hygiene."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import fitz
import pytest
from fastapi.testclient import TestClient

from pennledger.analytics import compute_1099_nec_watch, estimate_quarterly_taxes
from pennledger.app import create_app
from pennledger.exports import build_cpa_markdown, build_cpa_pdf
from pennledger.mercury_client import parse_bank_csv

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_parse_bank_csv_auto_detect_id_namespace_and_formats() -> None:
    # Auto-detect Mercury -> source=csv_import (reconciliation compatible)
    merc_csv = (
        "Date (UTC),Description,Amount,Status,Bank Description,Mercury ID\n"
        "2026-01-10,Acme,-10.00,Sent,Card memo,m_1\n"
    ).encode("utf-8")
    merc = parse_bank_csv(merc_csv, bank_format="auto")
    assert merc[0]["source"] == "csv_import" and merc[0]["mercury_id"] == "m_1"

    # Auto-detect Chase -> source=csv_chase (NOT csv_import!)
    chase_csv = (
        "Details,Posting Date,Description,Amount,Type,Balance,Reference Number\n"
        "DEBIT,01/15/2026,CLOUDFLARE,-25.00,ACH_DEBIT,1000.00,1\n"
        "CREDIT,01/16/2026,ACME CLIENT,1500.50,ACH_CREDIT,2500.50,2\n"
    ).encode("utf-8")
    chase = parse_bank_csv(chase_csv, bank_format="auto")
    assert len(chase) == 2
    assert chase[0]["source"] == "csv_chase"
    assert chase[0]["posted_at"] == "2026-01-15" and chase[0]["amount_cents"] == -2500
    assert chase[1]["counterparty"] == "ACME CLIENT" and chase[1]["amount_cents"] == 150050

    # Legacy Mercury dedupe: blank Bank Description produces SAME csv_ ID with or without Note
    m1 = (
        "Date (UTC),Description,Amount,Status,Bank Description,Note\n"
        "2026-01-10,Acme,-10.00,Sent,,\n"
    ).encode("utf-8")
    m2 = (
        "Date (UTC),Description,Amount,Status,Bank Description,Note\n"
        "2026-01-10,Acme,-10.00,Sent,,Edited note later\n"
    ).encode("utf-8")
    assert parse_bank_csv(m1, bank_format="auto")[0]["mercury_id"] == parse_bank_csv(m2, bank_format="auto")[0]["mercury_id"]

    # Chase credit card auto-detects as csv_chase with payment_method='card' (excluded from 1099-NEC watch)
    chase_cc = (
        "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
        "01/15/2026,01/16/2026,CONTRACTOR CO,Business,Sale,-2500.00,\n"
    ).encode("utf-8")
    chase_cc_rows = parse_bank_csv(chase_cc, bank_format="auto")
    assert chase_cc_rows[0]["source"] == "csv_chase" and chase_cc_rows[0]["payment_method"] == "card"
    chase_cc_rows[0]["contractor_1099_eligible"] = True
    assert compute_1099_nec_watch(chase_cc_rows, year=2026) == []

    # Stripe export with 'Created date (UTC)' timestamp format
    stripe_csv = (
        "Created date (UTC),Customer Description,Amount,Status\n"
        "2026-01-10 14:22,Client Plan,125.00,Paid\n"
    ).encode("utf-8")
    stripe_rows = parse_bank_csv(stripe_csv, bank_format="auto")
    assert stripe_rows[0]["source"] == "csv_stripe" and stripe_rows[0]["posted_at"] == "2026-01-10" and stripe_rows[0]["amount_cents"] == 12500

    # Two-bank explicit ID collision (both Transaction ID = 1) stay distinct
    chase_id_csv = (
        "Posting Date,Details,Description,Amount,Transaction ID\n"
        "01/15/2026,DEBIT,CLOUDFLARE,-25.00,1\n"
    ).encode("utf-8")
    relay_csv = (
        "Date,Payee,Description,Amount,Transaction ID\n"
        "2026-01-20,Jane Contractor,Invoice 7,-500.00,1\n"
    ).encode("utf-8")
    chase_id = parse_bank_csv(chase_id_csv, bank_format="auto")
    relay = parse_bank_csv(relay_csv, bank_format="auto", account_label="Relay Checking")
    assert relay[0]["source"] == "csv_relay"
    assert relay[0]["counterparty"] == "Jane Contractor"
    assert "Invoice 7" in relay[0]["description"]
    assert relay[0]["mercury_id"] != chase_id[0]["mercury_id"]

    # Amex auto-invert when invert_sign=None
    amex_csv = (
        "Date,Description,Amount,Extended Details\n"
        "02/03/2026,DELTA AIRLINES,420.10,Flight booking\n"
    ).encode("utf-8")
    amex = parse_bank_csv(amex_csv, bank_format="auto")
    assert len(amex) == 1 and amex[0]["source"] == "csv_amex"
    assert amex[0]["amount_cents"] == -42010 and amex[0]["payment_method"] == "card"

    # Auto-detect BofA-style leading summary lines -> source=csv_bofa (matches explicit bank_format='bofa')
    bofa_csv = (
        "Description,,Summary Amt.\n"
        "Beginning balance,,1000.00\n"
        "\n"
        "Date,Description,Amount,Running Bal.\n"
        "03/05/2026,HOSTING,-40.00,960.00\n"
    ).encode("utf-8")
    bofa = parse_bank_csv(bofa_csv, bank_format="auto")
    assert len(bofa) == 1 and bofa[0]["source"] == "csv_bofa" and bofa[0]["amount_cents"] == -4000

    # Duplicate explicit IDs: different rows stay distinct; identical rows collapse!
    dup_id_csv = (
        "Date,Payee,Description,Amount,Transaction ID\n"
        "2026-01-20,Vendor A,Item 1,-10.00,99\n"
        "2026-01-20,Vendor B,Item 2,-20.00,99\n"
        "2026-01-20,Vendor A,Item 1,-10.00,99\n"
    ).encode("utf-8")
    dup_rows = parse_bank_csv(dup_id_csv, bank_format="auto")
    assert dup_rows[0]["mercury_id"] != dup_rows[1]["mercury_id"]
    assert dup_rows[0]["mercury_id"] == dup_rows[2]["mercury_id"]

    # Unsigned exports with Transaction Type or free-text Details + Type columns
    tt_csv = (
        "Date,Description,Transaction Type,Amount\n"
        "2026-03-10,Coffee,Debit,12.50\n"
        "2026-03-11,Client,Credit,500.00\n"
    ).encode("utf-8")
    tt = parse_bank_csv(tt_csv, bank_format="generic")
    assert tt[0]["amount_cents"] == -1250 and tt[1]["amount_cents"] == 50000

    free_details_csv = (
        "Date,Details,Type,Amount\n"
        "2026-03-10,Coffee Shop,Debit,8.00\n"
        "2026-03-11,Client Deposit,Credit,250.00\n"
    ).encode("utf-8")
    fd_rows = parse_bank_csv(free_details_csv, bank_format="generic")
    assert fd_rows[0]["amount_cents"] == -800 and fd_rows[1]["amount_cents"] == 25000

    # Non-zero rate with state_label='None' MUST NOT print 'No State Tax (0%)' or 'No State Income Tax'
    odd = estimate_quarterly_taxes(100_000, state_tax_rate="0.05", state_label="None", year=2026)
    assert "No State Tax (0%)" not in odd["note"] and "5%" in odd["note"]
    odd_md = build_cpa_markdown(
        year=2026,
        pnl={"income_cents": 0, "gross_expense_cents": 0, "deductible_expense_cents": 0, "net_profit_cents": 0, "meals_non_deductible_cents": 0, "excluded_transfers_cents": 0, "owner_draws_cents": 0, "owner_contributions_cents": 0, "uncategorized_count": 0, "by_category": []},
        tax=odd,
        watch_1099=[],
    )
    assert "No State Income Tax" not in odd_md and "5%" in odd_md

    # Unsigned amounts with explicit Debit/Credit direction column
    unsigned_csv = (
        "Date,Description,Details,Amount\n"
        "2026-03-10,Coffee,Debit,12.50\n"
        "2026-03-11,Client,Credit,500.00\n"
    ).encode("utf-8")
    unsigned = parse_bank_csv(unsigned_csv, bank_format="generic")
    assert unsigned[0]["amount_cents"] == -1250 and unsigned[1]["amount_cents"] == 50000

    # Split Debit / Credit columns
    split_csv = (
        "Date,Payee,Debit,Credit,Memo\n"
        "2026-03-01,Office Depot,45.99,,Paper\n"
        "2026-03-02,Client Co,,2000.00,Invoice 42\n"
        "2026-03-03,Blank Row,,,\n"
    ).encode("utf-8")
    split = parse_bank_csv(split_csv, bank_format="generic")
    assert len(split) == 2
    assert split[0]["amount_cents"] == -4599 and split[1]["amount_cents"] == 200000

    with pytest.raises(ValueError, match="Unsupported bank_format"):
        parse_bank_csv(chase_csv, bank_format="not_a_bank")


def test_configurable_state_tax_formatting_and_validation(tmp_path: Path) -> None:
    empty_pnl = {
        "income_cents": 0, "gross_expense_cents": 0, "deductible_expense_cents": 0,
        "net_profit_cents": 0, "meals_non_deductible_cents": 0, "excluded_transfers_cents": 0,
        "owner_draws_cents": 0, "owner_contributions_cents": 0, "uncategorized_count": 0, "by_category": [],
    }
    zero = estimate_quarterly_taxes(1_000_000, federal_effective_rate="0.22", state_tax_rate="0", state_label="None", year=2026)
    assert zero["state_tax_cents"] == 0 and zero["pa_tax_cents"] == 0
    md_zero = build_cpa_markdown(year=2026, pnl=empty_pnl, tax=zero, watch_1099=[])
    assert "No State Income Tax (0%)" in md_zero
    assert "None Income Tax" not in md_zero

    # 0.10 MUST render as '10%' (NEVER scientific notation '1E+1%') in note, Markdown, and PDF!
    ten = estimate_quarterly_taxes(1_000_000, federal_effective_rate="0.22", state_tax_rate="0.10", state_label="CA\n`inj`", year=2026)
    assert ten["state_tax_cents"] == 100000
    assert "10%" in ten["note"] and "1E+1" not in ten["note"]
    assert "\n" not in ten["note"] and "`" not in ten["note"]
    md_ten = build_cpa_markdown(year=2026, pnl=empty_pnl, tax=ten, watch_1099=[])
    assert "CA inj Income Tax (10%)" in md_ten and "1E+1" not in md_ten

    pdf_path = tmp_path / "ten.pdf"
    build_cpa_pdf(year=2026, pnl=empty_pnl, tax=ten, watch_1099=[], out_path=pdf_path)
    with fitz.open(pdf_path) as doc:
        txt = doc.load_page(0).get_text()
        assert "10%" in txt and "1E+1" not in txt

    for bad in ("NaN", "inf", "-0.01", "0.50", "abc"):
        with pytest.raises(ValueError):
            estimate_quarterly_taxes(100_000, state_tax_rate=bad, year=2026)

    # IRS Schedule SE $400 net-earnings floor (unrounded 92.35%: <= $433.13 => $0, $433.14 => taxed)
    below_floor = estimate_quarterly_taxes(43_313, federal_effective_rate="0.22", state_tax_rate="0.0307", year=2026)
    assert below_floor["se_tax_cents"] == 0 and below_floor["se_half_deduction_cents"] == 0
    assert "estimated tax ÷ 4" in below_floor["note"]
    above_floor = estimate_quarterly_taxes(43_314, federal_effective_rate="0.22", state_tax_rate="0.0307", year=2026)
    assert above_floor["se_tax_cents"] > 0

    # Pipe & backslash escaping in Markdown exports, and bare debit/credit stay on 1099 watch
    from pennledger.analytics import compute_1099_nec_watch, is_card_payment
    assert not is_card_payment("debit") and not is_card_payment("credit")
    assert is_card_payment("debitCardTransaction") and is_card_payment("card")
    watch = compute_1099_nec_watch([
        {
            "posted_at": "2026-05-01",
            "amount_cents": -250_000,
            "counterparty": r"Acme \| Design",
            "payment_method": "debit",
            "status": "posted",
            "contractor_1099_eligible": True,
        }
    ])
    assert len(watch) == 1 and watch[0]["threshold_reached"] is True
    md_all = build_cpa_markdown(year=None, pnl=empty_pnl, tax=above_floor, watch_1099=watch)
    assert r"Acme \\\| Design" in md_all
    assert "Per-year federal thresholds applied: $600 for 2025 & earlier, $2,000 for 2026+" in md_all


def test_api_multi_bank_csv_and_state_tax_errors(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    client = TestClient(app, base_url="http://127.0.0.1")

    amex_csv = b"Date,Description,Amount,Extended Details\n04/01/2026,HOSTING,99.00,Cloud\n"
    # Simulate exact UI default payload: bank_format="auto", invert_sign=""
    r = client.post(
        "/api/import/csv",
        data={"account_label": "Amex Biz", "bank_format": "auto", "invert_sign": ""},
        files={"file": ("amex.csv", amex_csv, "text/csv")},
    )
    assert r.status_code == 200 and r.json()["inserted"] == 1
    tx = client.get("/api/transactions").json()["transactions"][0]
    assert tx["amount_cents"] == -9900 and tx["source"] == "csv_amex"

    # Assert app.js clears checkbox leaving Amex and sends "" on auto + unchecked
    app_js = (REPO_ROOT / "src" / "pennledger" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'csvInvChk.checked = csvFmtSel.value === "amex";' in app_js
    assert 'fmtVal === "auto"' in app_js

    assert client.post(
        "/api/import/csv",
        data={"bank_format": "invalid"},
        files={"file": ("x.csv", amex_csv, "text/csv")},
    ).status_code == 400

    assert client.get("/api/overview?state_rate=0.99").status_code == 400
    assert client.get("/api/overview?state_rate=NaN").status_code == 400
    assert "No State Income Tax (0%)" in client.get("/api/export/cpa.md?state_rate=0&state_label=FL").text


def test_optional_denylist_hygiene_scan() -> None:
    """Scan all git-tracked paths and contents against RELEASE_HYGIENE_DENYLIST when provided."""
    raw = (os.environ.get("RELEASE_HYGIENE_DENYLIST") or "").strip()
    if not raw:
        pytest.skip("RELEASE_HYGIENE_DENYLIST unset")
    terms = [t.strip() for t in raw.split(",") if t.strip()]
    pattern = re.compile("|".join(re.escape(t) for t in terms), re.IGNORECASE)
    listed_bytes = subprocess.check_output(["git", "-C", str(REPO_ROOT), "ls-files", "-z"], timeout=10)
    for rel_b in listed_bytes.split(b"\x00"):
        if not rel_b:
            continue
        rel = rel_b.decode("utf-8", errors="surrogateescape")
        if pattern.search(rel):
            pytest.fail(f"Denied term found in tracked filename {rel}", pytrace=False)
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if pattern.search(text):
            pytest.fail(f"Denied term found in tracked file {rel}", pytrace=False)


def test_launchers_loopback_and_hardened() -> None:
    run_sh = (REPO_ROOT / "scripts" / "run-local.sh").read_text(encoding="utf-8")
    assert 'HOST="${PENNLEDGER_HOST:-127.0.0.1}"' in run_sh
    assert '--host "$HOST"' in run_sh
    assert "0.0.0.0" not in run_sh

    win_bat = (REPO_ROOT / "scripts" / "launch-windows.bat").read_text(encoding="utf-8")
    assert 'set "HOST=127.0.0.1"' in win_bat
    assert "--host %HOST% --port %PORT%" in win_bat
    assert "0.0.0.0" not in win_bat
    assert not re.search(r"^\s*echo\b.*%PENNLEDGER_DATA_DIR%", win_bat, re.IGNORECASE | re.MULTILINE)
    assert "sys.version_info >= (3, 11)" in win_bat
    assert "if errorlevel 1 pause" in win_bat
    assert ' -I -c "import pennledger"' in win_bat
    assert '\\"' not in win_bat  # cmd.exe does not support \" escaping

    mac_cmd = (REPO_ROOT / "scripts" / "launch-macos.command").read_text(encoding="utf-8")
    assert 'HOST="127.0.0.1"' in mac_cmd
    assert '--host "$HOST"' in mac_cmd
    assert "0.0.0.0" not in mac_cmd
    assert "sys.version_info >= (3, 11)" in mac_cmd
    assert ' -I -c "import pennledger"' in mac_cmd
    if os.name == "posix":
        assert os.access(REPO_ROOT / "scripts" / "launch-macos.command", os.X_OK)

    if shutil.which("bash"):
        for name in ("run-local.sh", "launch-macos.command"):
            proc = subprocess.run(["bash", "-n", str(REPO_ROOT / "scripts" / name)], capture_output=True, text=True, timeout=10)
            assert proc.returncode == 0, proc.stderr
