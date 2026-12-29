"""Tests for synthetic demo business seeder (/api/demo/seed), version bump, and social preview card."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

import pennledger
from pennledger.app import create_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_demo_seed_idempotent_totals_and_csrf_guard(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "demo_books", llm_url="http://127.0.0.1:1")
    client = TestClient(app, base_url="http://127.0.0.1")

    # CSRF / Origin guard blocks cross-origin and cross-site POSTs to /api/demo/seed
    assert client.post("/api/demo/seed", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/api/demo/seed", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert (
        client.post(
            "/api/demo/seed",
            headers={"Host": "[::1]:8770", "Origin": "http://127.0.0.1:8770"},
        ).status_code
        == 403
    )

    # First seed populates 12 synthetic transactions + 2 rules
    r1 = client.post("/api/demo/seed")
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["ok"] is True
    assert b1["business_name"] == "Acme Design Studio"
    assert b1["inserted"] == 12
    assert b1["updated"] == 0
    assert b1["rules_seeded"] == 2

    txs = client.get("/api/transactions?year=2026").json()["transactions"]
    rules = client.get("/api/rules").json()["rules"]
    assert len(txs) == 12
    assert len(rules) == 2

    # Second seed (including matching IPv6 Origin) is strictly idempotent
    r2 = client.post(
        "/api/demo/seed",
        headers={"Host": "[::1]:8770", "Origin": "http://[::1]:8770"},
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["inserted"] == 0
    assert b2["updated"] == 12
    assert len(client.get("/api/transactions?year=2026").json()["transactions"]) == 12
    assert len(client.get("/api/rules").json()["rules"]) == 2

    # Verify exact integer-cent P&L and 1099-NEC totals
    ov = client.get("/api/overview?year=2026").json()
    pnl = ov["pnl"]
    assert pnl["income_cents"] == 1_450_000
    assert pnl["gross_expense_cents"] == 361_850
    assert pnl["meals_non_deductible_cents"] == 6_025
    assert pnl["deductible_expense_cents"] == 355_825
    assert pnl["net_profit_cents"] == 1_094_175
    assert pnl["owner_draws_cents"] == 150_000
    assert pnl["excluded_transfers_cents"] == -200_000
    assert pnl["uncategorized_count"] == 0
    assert ov["runway"]["total_cash_cents"] == 2_845_000

    watch = {row["vendor"]: row for row in ov["watch_1099"]}
    assert watch["Jordan Rivera"]["total_paid_cents"] == 235_000
    assert watch["Jordan Rivera"]["threshold_reached"] is True
    assert watch["Taylor Brooks"]["total_paid_cents"] == 85_000
    assert watch["Taylor Brooks"]["threshold_reached"] is False


def test_social_preview_image_and_version_and_ui_hook() -> None:
    social = REPO_ROOT / "docs" / "social-preview.png"
    assert social.is_file()
    with Image.open(social) as im:
        assert im.format == "PNG"
        assert im.size == (1200, 630)

    assert pennledger.__version__ == "0.1.1"
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.1.1"' in pyproject

    static_dir = REPO_ROOT / "src" / "pennledger" / "static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    assert 'id="loadDemoBtn"' in html
    assert "Load Sample Business" in html
    assert "/api/demo/seed" in js


def test_demo_seed_refuses_populated_ledger_without_mutation(tmp_path):
    from fastapi.testclient import TestClient
    from pennledger.app import create_app
    from pennledger.ledger import LedgerStore

    store = LedgerStore(tmp_path / "vault")
    store.upsert_accounts([{
        "mercury_id": "real_checking_1",
        "name": "Real Checking",
        "account_type": "checking",
        "status": "active",
        "current_balance_cents": 500_000,
        "available_balance_cents": 500_000,
        "last4": "9999",
    }])
    store.upsert_transactions([{
        "mercury_id": "real_tx_1",
        "account_mercury_id": "real_checking_1",
        "posted_at": "2026-02-05",
        "amount_cents": -125_000,
        "counterparty": "Jordan Rivera",
        "description": "UX prototyping milestone 1",
        "payment_method": "ach",
        "status": "sent",
        "source": "mercury_api",
    }])
    real_tx = store.list_transactions()[0]
    store.update_transaction(real_tx["id"], category="Owner Draw")
    store.add_rule("Jordan Rivera", "Owner Draw", contractor_1099_eligible=False, apply_existing=False)

    app = create_app(data_dir=tmp_path / "vault")
    client = TestClient(app, base_url="http://127.0.0.1:8770")
    resp = client.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"})
    assert resp.status_code == 409
    txs = store.list_transactions()
    assert len(txs) == 1
    assert txs[0]["mercury_id"] == "real_tx_1"
    assert txs[0]["category"] == "Owner Draw"
    rules = store.list_rules()
    assert len(rules) == 1
    assert rules[0]["category"] == "Owner Draw"
    assert rules[0]["contractor_1099_eligible"] is False


def test_demo_seed_isolated_409_guards(tmp_path: Path) -> None:
    from pennledger.ledger import LedgerStore

    # 1) Rule-only collision on same pattern ("Jordan Rivera") with different category/1099 flag
    dir_rule = tmp_path / "rule_only"
    s_rule = LedgerStore(dir_rule)
    s_rule.add_rule("Jordan Rivera", "Owner Draw", contractor_1099_eligible=False, apply_existing=False)
    c_rule = TestClient(create_app(data_dir=dir_rule, llm_url="http://127.0.0.1:1"), base_url="http://127.0.0.1:8770")
    assert c_rule.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 409
    assert s_rule.list_rules()[0]["category"] == "Owner Draw"
    assert s_rule.list_rules()[0]["contractor_1099_eligible"] is False
    assert s_rule.list_transactions() == []

    # 2) Rule-only collision where category matches but contractor_1099_eligible differs
    dir_flag = tmp_path / "rule_flag"
    s_flag = LedgerStore(dir_flag)
    s_flag.add_rule("Jordan Rivera", "Contractor Services", contractor_1099_eligible=False, apply_existing=False)
    c_flag = TestClient(create_app(data_dir=dir_flag, llm_url="http://127.0.0.1:1"), base_url="http://127.0.0.1:8770")
    assert c_flag.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 409
    assert s_flag.list_rules()[0]["contractor_1099_eligible"] is False

    # 2b) Rule-only collision where 1099 flag matches but category differs
    dir_cat = tmp_path / "rule_cat"
    s_cat = LedgerStore(dir_cat)
    s_cat.add_rule("Jordan Rivera", "Owner Draw", contractor_1099_eligible=True, apply_existing=False)
    c_cat = TestClient(create_app(data_dir=dir_cat, llm_url="http://127.0.0.1:1"), base_url="http://127.0.0.1:8770")
    assert c_cat.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 409
    assert s_cat.list_rules()[0]["category"] == "Owner Draw"
    assert s_cat.list_rules()[0]["contractor_1099_eligible"] is True

    # 2c) Rule-only collision with non-canonical stored integer flag (2 != 1)
    dir_int = tmp_path / "rule_int"
    s_int = LedgerStore(dir_int)
    s_int.add_rule("Jordan Rivera", "Contractor Services", contractor_1099_eligible=True, apply_existing=False)
    with s_int._tx() as conn:
        conn.execute("UPDATE rules SET contractor_1099_eligible = 2 WHERE pattern = ?", ("Jordan Rivera",))
    c_int = TestClient(create_app(data_dir=dir_int, llm_url="http://127.0.0.1:1"), base_url="http://127.0.0.1:8770")
    assert c_int.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 409
    with s_int._connect() as conn:
        assert conn.execute("SELECT contractor_1099_eligible FROM rules WHERE pattern = ?", ("Jordan Rivera",)).fetchone()[0] == 2

    # 2d) Transaction-only populated ledger
    dir_tx = tmp_path / "tx_only"
    s_tx = LedgerStore(dir_tx)
    s_tx.upsert_transactions([{
        "mercury_id": "solo_real_tx_1",
        "account_mercury_id": "solo_acct",
        "posted_at": "2026-02-05",
        "amount_cents": -50_000,
        "counterparty": "Acme Vendor",
        "description": "Real solo tx",
        "payment_method": "ach",
        "status": "sent",
        "source": "mercury_api",
    }])
    c_tx = TestClient(create_app(data_dir=dir_tx, llm_url="http://127.0.0.1:1"), base_url="http://127.0.0.1:8770")
    assert c_tx.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 409
    assert len(s_tx.list_transactions()) == 1
    assert s_tx.list_transactions()[0]["mercury_id"] == "solo_real_tx_1"

    # 3) Account-only populated ledger
    dir_acct = tmp_path / "acct_only"
    s_acct = LedgerStore(dir_acct)
    s_acct.upsert_accounts([{
        "mercury_id": "real_checking_only",
        "name": "Real Checking",
        "account_type": "checking",
        "status": "active",
        "current_balance_cents": 100_000,
        "available_balance_cents": 100_000,
        "last4": "1111",
    }])
    c_acct = TestClient(create_app(data_dir=dir_acct, llm_url="http://127.0.0.1:1"), base_url="http://127.0.0.1:8770")
    assert c_acct.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 409
    assert len(s_acct.list_accounts()) == 1
    assert s_acct.list_accounts()[0]["mercury_id"] == "real_checking_only"

    # 4) Receipt-only populated ledger
    dir_rec = tmp_path / "rec_only"
    s_rec = LedgerStore(dir_rec)
    s_rec.add_receipt(
        receipt_id="0123456789abcdef",
        title="Hardware Receipt",
        original_filename="rec.png",
        image_relpath="receipts/0123456789abcdef/rec.png",
        ocr_text="TOTAL $12.34",
        ocr_engine="stub",
        ocr_notes="",
    )
    c_rec = TestClient(create_app(data_dir=dir_rec, llm_url="http://127.0.0.1:1"), base_url="http://127.0.0.1:8770")
    assert c_rec.post("/api/demo/seed", headers={"Origin": "http://127.0.0.1:8770"}).status_code == 409
    assert len(s_rec.list_receipts()) == 1
    assert s_rec.list_transactions() == []


def test_demo_seed_source_excluded_from_cross_source_reconciliation(tmp_path: Path) -> None:
    from pennledger.ledger import LedgerStore

    store = LedgerStore(tmp_path / "recon")
    store.upsert_transactions([{
        "mercury_id": "real_api_tx_1",
        "account_mercury_id": "real_acct",
        "posted_at": "2026-02-05",
        "amount_cents": -125_000,
        "counterparty": "Jordan Rivera",
        "description": "Original API description",
        "payment_method": "ach",
        "status": "sent",
        "source": "mercury_api",
    }])
    store.update_transaction(store.list_transactions()[0]["id"], category="Owner Draw")

    # Even if demo_seed rows are passed directly to upsert_transactions, Pass 2 must NOT merge them into mercury_api.
    res = store.upsert_transactions([{
        "mercury_id": "demo_acme_tx_04",
        "account_mercury_id": "demo_acme_checking",
        "posted_at": "2026-02-05",
        "amount_cents": -125_000,
        "counterparty": "Jordan Rivera",
        "description": "Synthetic demo description",
        "payment_method": "ach",
        "status": "sent",
        "source": "demo_seed",
    }])
    assert res == {"inserted": 1, "updated": 0}
    txs = {t["mercury_id"]: t for t in store.list_transactions()}
    assert len(txs) == 2
    assert txs["real_api_tx_1"]["source"] == "mercury_api"
    assert txs["real_api_tx_1"]["csv_id"] is None
    assert txs["real_api_tx_1"]["category"] == "Owner Draw"
    assert txs["real_api_tx_1"]["description"] == "Original API description"
    assert txs["demo_acme_tx_04"]["source"] == "demo_seed"

    # Pass 1 exact-ID collision: a cross-source row sharing a demo mercury_id must raise instead of overwriting.
    import pytest
    with pytest.raises(ValueError, match="Cross-source mercury_id collision"):
        store.upsert_transactions([{
            "mercury_id": "demo_acme_tx_04",
            "account_mercury_id": "real_acct",
            "posted_at": "2026-02-05",
            "amount_cents": -12_345,
            "counterparty": "Real Import",
            "description": "Imported collision",
            "payment_method": "ach",
            "status": "sent",
            "source": "csv_import",
        }])
    assert {t["mercury_id"]: t for t in store.list_transactions()}["demo_acme_tx_04"]["amount_cents"] == -125_000
