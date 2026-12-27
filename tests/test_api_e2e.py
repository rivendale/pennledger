"""End-to-end API, CSP, CSRF, CSV import, rules, receipts, and CLI smoke tests for PennLedger."""

from __future__ import annotations

import inspect
import io
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import uvicorn
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from pennledger.app import create_app
from pennledger.cli import main as cli_main
from pennledger.ledger import LedgerStore
from pennledger.security import LocalOnlyViolationError, ensure_data_dir


def _receipt_png() -> bytes:
    im = Image.new("RGB", (640, 220), color=(255, 255, 255))
    d = ImageDraw.Draw(im)
    d.text((24, 30), "ACME HARDWARE STORE", fill=(0, 0, 0))
    d.text((24, 80), "Date: 2026-04-02", fill=(0, 0, 0))
    d.text((24, 130), "TOTAL $149.99", fill=(0, 0, 0))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_full_pennledger_api_security_and_cli(tmp_path: Path) -> None:
    data_dir = tmp_path / "books"
    app = create_app(data_dir=data_dir, llm_url="http://127.0.0.1:1")
    client = TestClient(app, base_url="http://127.0.0.1")

    h = client.get("/api/health")
    assert h.status_code == 200
    assert "default-src 'self'" in h.headers["content-security-policy"]
    assert h.headers["cache-control"] == "no-store"

    # Malformed Host returns 400 with CSP; IPv6 POST Origin allow/deny
    for bad_host in ("evil.example.com", "[", "localhost:8770/x?", "localhost:99999", "::1"):
        r400 = client.get("/api/health", headers={"Host": bad_host})
        assert r400.status_code == 400 and "default-src 'self'" in r400.headers["content-security-policy"]
    assert client.post("/api/rules", json={"pattern": "aws", "category": "Software & Cloud Hosting"}, headers={"Host": "[::1]:8770", "Origin": "http://[::1]:8770"}).status_code == 200
    assert client.post("/api/rules", json={"pattern": "bad", "category": "Software & Cloud Hosting"}, headers={"Host": "[::1]:8770", "Origin": "http://127.0.0.1:8770"}).status_code == 403
    assert client.post("/api/rules", json={"pattern": "xs", "category": "Software & Cloud Hosting"}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403

    # CSV import + rule auto-tagging + idempotent re-import + internalTransfer auto-tag + cross-source API dedupe
    csv_bytes = (
        "Date (UTC),Description,Amount,Status,Payment Method\n"
        "2026-04-02,ACME Hardware Store,-149.99,Sent,Card\n"
        "2026-04-05,Client LLC,2500.00,Sent,ACH\n"
        "2026-04-06,Contractor Bob,-2100.00,Sent,ACH\n"
        "2026-04-07,Mercury Savings,-500.00,Sent,internalTransfer\n"
    ).encode("utf-8")
    imp1 = client.post("/api/import/csv", files={"file": ("mercury.csv", csv_bytes, "text/csv")})
    assert imp1.status_code == 200 and imp1.json()["inserted"] == 4
    imp2 = client.post("/api/import/csv", files={"file": ("mercury.csv", csv_bytes, "text/csv")})
    assert imp2.status_code == 200 and imp2.json()["inserted"] == 0 and imp2.json()["updated"] == 4

    # Cross-source API sync reconciles existing CSV row instead of double-counting (B5)
    store = LedgerStore(data_dir)
    recon = store.sync_mercury_batch(
        [{"mercury_id": "acct_1", "name": "Ops Checking", "current_balance_cents": 1000000}],
        [{"mercury_id": "api_bob_1", "account_mercury_id": "acct_1", "posted_at": "2026-04-06", "amount_cents": -210000, "counterparty": "Contractor Bob", "description": "Invoice 9", "payment_method": "ach", "status": "sent", "source": "mercury_api"}],
    )
    assert recon["inserted"] == 0 and recon["updated"] == 1

    rule_res = client.post("/api/rules", json={"pattern": "contractor bob", "category": "Contractor Services", "contractor_1099_eligible": True})
    assert rule_res.status_code == 200 and rule_res.json()["rule"]["applied_count"] == 1

    ov = client.get("/api/overview?year=2026").json()
    assert ov["pnl"]["income_cents"] == 250000
    assert ov["pnl"]["excluded_transfers_cents"] == -50000  # internalTransfer auto-categorized (B6)
    assert ov["threshold_1099_cents"] == 200000
    assert ov["watch_1099"][0]["vendor"] == "Contractor Bob" and ov["watch_1099"][0]["threshold_reached"] is True

    # Receipt upload + Tesseract OCR + match + delete cleanup
    rec_up = client.post(
        "/api/receipts",
        data={"title": "Hardware Receipt", "ocr_engine": "tesseract"},
        files={"file": ("rec.png", _receipt_png(), "image/png")},
    )
    assert rec_up.status_code == 200
    rec_id = rec_up.json()["receipt"]["id"]
    assert client.get(f"/api/receipts/{rec_id}/image").status_code == 200
    assert client.delete(f"/api/receipts/{rec_id}").status_code == 200
    assert not (data_dir / "receipts" / rec_id).exists()

    # Exports (CSV, MD, PDF temp cleanup)
    assert client.get("/api/export/transactions.csv?year=2026").status_code == 200
    assert "PA Personal Income Tax" in client.get("/api/export/cpa.md?year=2026").text
    pdf = client.get("/api/export/cpa.pdf?year=2026")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-")
    assert list((data_dir / "exports").glob("*.pdf")) == []

    # Stale export sweep ignores unrelated PDFs and uppercase hex
    exp = data_dir / "exports"
    keep = exp / "keep_me.pdf"
    upper = exp / "0123456789ABCDEF_upper.pdf"
    stale = exp / "0123456789abcdef_stale.pdf"
    for f in (keep, upper, stale):
        f.write_bytes(b"%PDF-")
        os.utime(f, (1000, 1000))
    LedgerStore(data_dir)
    assert keep.exists() and upper.exists() and not stale.exists()

    # CLI serve uses access_log=False, factory=True, preserves symlinks
    with patch("pennledger.cli.uvicorn.run") as mock_run:
        assert cli_main(["serve", "--host", "127.0.0.1", "--port", "8770", "--data-dir", str(tmp_path / "cli")]) == 0
        _, kw = mock_run.call_args
        sig = inspect.signature(uvicorn.Config.__init__)
        for k in kw:
            assert k in sig.parameters
        assert kw["access_log"] is False and kw["factory"] is True
    real = tmp_path / "real_b"
    real.mkdir()
    link = tmp_path / "link_b"
    link.symlink_to(real)
    with patch("pennledger.cli.uvicorn.run"):
        cli_main(["serve", "--data-dir", str(link)])
    with pytest.raises(LocalOnlyViolationError):
        ensure_data_dir()
    os.environ.pop("PENNLEDGER_DATA_DIR", None)


def test_cross_source_2x2_failed_retry_and_status_protection(tmp_path: Path) -> None:
    store = LedgerStore(tmp_path / "recon")

    # Case 1: 2x2 identical same-day charges (CSV first, then API) -> MUST stay 2 rows, never 4!
    csv_dup = [
        {"mercury_id": "csv_c1", "posted_at": "2026-05-01", "amount_cents": -1250, "counterparty": "Cafe", "description": "", "payment_method": "card", "status": "sent", "source": "csv_import"},
        {"mercury_id": "csv_c2", "posted_at": "2026-05-01", "amount_cents": -1250, "counterparty": "Cafe", "description": "", "payment_method": "card", "status": "sent", "source": "csv_import"},
    ]
    api_dup = [
        {"mercury_id": "api_c1", "posted_at": "2026-05-01", "amount_cents": -1250, "counterparty": "Cafe", "description": "", "payment_method": "debitCardTransaction", "status": "sent", "source": "mercury_api"},
        {"mercury_id": "api_c2", "posted_at": "2026-05-01", "amount_cents": -1250, "counterparty": "Cafe", "description": "", "payment_method": "debitCardTransaction", "status": "sent", "source": "mercury_api"},
    ]
    assert store.upsert_transactions(csv_dup)["inserted"] == 2
    assert store.upsert_transactions(api_dup)["inserted"] == 0
    assert len(store.list_transactions()) == 2
    # Re-importing the CSV after reconciliation stays idempotent
    assert store.upsert_transactions(csv_dup)["inserted"] == 0
    assert len(store.list_transactions()) == 2

    # Case 2: Failed + same-day retry (API first with reversed/sent, then old CSV) -> never drop sent or overwrite reversed!
    api_pair = [
        {"mercury_id": "api_fail", "posted_at": "2026-05-02", "amount_cents": -50000, "counterparty": "Vendor X", "description": "", "payment_method": "ach", "status": "reversed", "source": "mercury_api"},
        {"mercury_id": "api_ok", "posted_at": "2026-05-02", "amount_cents": -50000, "counterparty": "Vendor X", "description": "", "payment_method": "ach", "status": "sent", "source": "mercury_api"},
    ]
    csv_old = [
        {"mercury_id": "csv_x1", "posted_at": "2026-05-02", "amount_cents": -50000, "counterparty": "Vendor X", "description": "", "payment_method": "ach", "status": "sent", "source": "csv_import"},
        {"mercury_id": "csv_x2", "posted_at": "2026-05-02", "amount_cents": -50000, "counterparty": "Vendor X", "description": "", "payment_method": "ach", "status": "failed", "source": "csv_import"},
    ]
    assert store.upsert_transactions(api_pair)["inserted"] == 2
    assert store.upsert_transactions(csv_old)["inserted"] == 0
    vx_statuses = sorted(t["status"] for t in store.list_transactions(q="vendor x"))
    assert vx_statuses == ["reversed", "sent"]  # Old CSV did NOT overwrite API's reversed status!

    # Case 3: CSV Uncategorized reconciled with API internalTransfer auto-upgrades category (S6)
    store.upsert_transactions([
        {"mercury_id": "csv_tr1", "posted_at": "2026-05-03", "amount_cents": -99900, "counterparty": "Savings", "description": "", "payment_method": "other", "status": "sent", "source": "csv_import"},
    ])
    store.upsert_transactions([
        {"mercury_id": "api_tr1", "posted_at": "2026-05-03", "amount_cents": -99900, "counterparty": "Savings", "description": "", "payment_method": "internalTransfer", "status": "sent", "source": "mercury_api"},
    ])
    tr_row = store.list_transactions(q="savings")[0]
    assert tr_row["category"] == "Internal Transfer" and tr_row["is_transfer"] is True

    # Case 4 (R3-B1): Repeated mercury_id inside ONE batch must dedupe (last wins), not raise UNIQUE error
    rep_res = store.upsert_transactions([
        {"mercury_id": "dup_batch_1", "posted_at": "2026-05-04", "amount_cents": -1000, "counterparty": "Dup", "description": "old", "payment_method": "card", "status": "pending", "source": "csv_import"},
        {"mercury_id": "dup_batch_1", "posted_at": "2026-05-04", "amount_cents": -1000, "counterparty": "Dup", "description": "new", "payment_method": "card", "status": "sent", "source": "csv_import"},
    ])
    assert rep_res["inserted"] == 1
    assert store.list_transactions(q="dup")[0]["status"] == "sent"

    # Case 5 (R3-B2): Explicit-ID CSV -> API reversed -> CSV re-import MUST promote source and preserve reversed!
    store.upsert_transactions([
        {"mercury_id": "explicit_X", "posted_at": "2026-05-05", "amount_cents": -4000, "counterparty": "ExplicitV", "description": "", "payment_method": "ach", "status": "sent", "source": "csv_import"},
    ])
    store.upsert_transactions([
        {"mercury_id": "explicit_X", "posted_at": "2026-05-05", "amount_cents": -4000, "counterparty": "ExplicitV", "description": "", "payment_method": "ach", "status": "reversed", "source": "mercury_api"},
    ])
    store.upsert_transactions([
        {"mercury_id": "explicit_X", "posted_at": "2026-05-05", "amount_cents": -4000, "counterparty": "ExplicitV", "description": "", "payment_method": "ach", "status": "sent", "source": "csv_import"},
    ])
    ex_row = store.list_transactions(q="explicitv")[0]
    assert ex_row["source"] == "mercury_api" and ex_row["status"] == "reversed"

    # Case 6 (S1): Unicode counterparty casefold reconciliation
    store.upsert_transactions([
        {"mercury_id": "csv_cafe_u", "posted_at": "2026-05-06", "amount_cents": -750, "counterparty": "CAFÉ ROMA", "description": "", "payment_method": "card", "status": "sent", "source": "csv_import"},
    ])
    store.upsert_transactions([
        {"mercury_id": "api_cafe_u", "posted_at": "2026-05-06", "amount_cents": -750, "counterparty": "café roma", "description": "", "payment_method": "debitCardTransaction", "status": "sent", "source": "mercury_api"},
    ])
    assert len([t for t in store.list_transactions() if "roma" in t["counterparty"].casefold()]) == 1

    # Case 7 (S3): Legacy DB without csv_id column migrates cleanly
    import sqlite3
    leg_dir = tmp_path / "legacy_db"
    (leg_dir / "db").mkdir(parents=True)
    with sqlite3.connect(leg_dir / "db" / "pennledger.sqlite3") as c:
        c.execute(
            "CREATE TABLE transactions (id TEXT PRIMARY KEY, mercury_id TEXT NOT NULL UNIQUE, account_mercury_id TEXT NOT NULL DEFAULT '', posted_at TEXT NOT NULL, amount_cents INTEGER NOT NULL, counterparty TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', payment_method TEXT NOT NULL DEFAULT 'other', status TEXT NOT NULL DEFAULT 'posted', source TEXT NOT NULL DEFAULT 'csv_import', category TEXT NOT NULL DEFAULT 'Uncategorized', schedule_c_line TEXT NOT NULL DEFAULT '', deductible_pct INTEGER NOT NULL DEFAULT 100, is_transfer INTEGER NOT NULL DEFAULT 0, is_owner_draw INTEGER NOT NULL DEFAULT 0, contractor_1099_eligible INTEGER NOT NULL DEFAULT 0, manually_categorized INTEGER NOT NULL DEFAULT 0, notes TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
        )
    leg_store = LedgerStore(leg_dir)
    assert leg_store.upsert_transactions([
        {"mercury_id": "mig_1", "posted_at": "2026-05-07", "amount_cents": -100, "counterparty": "Mig", "description": "", "payment_method": "card", "status": "sent", "source": "csv_import"}
    ])["inserted"] == 1
