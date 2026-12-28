"""Strictly synthetic, fictional sample business seeder ('Acme Design Studio') for PennLedger."""

from __future__ import annotations

from typing import Any

from pennledger.ledger import LedgerStore, _utc_now

DEMO_BUSINESS_NAME = "Acme Design Studio"

DEMO_ACCOUNT: dict[str, Any] = {
    "mercury_id": "demo_acme_checking",
    "name": "Acme Design Studio Checking",
    "account_type": "checking",
    "status": "active",
    "current_balance_cents": 2_845_000,
    "available_balance_cents": 2_845_000,
    "last4": "4201",
}

DEMO_RULES: tuple[dict[str, Any], ...] = (
    {
        "pattern": "PixelCloud",
        "category": "Software & Cloud Hosting",
        "contractor_1099_eligible": False,
    },
    {
        "pattern": "Jordan Rivera",
        "category": "Contractor Services",
        "contractor_1099_eligible": True,
    },
)

# 12 synthetic integer-cent transactions for 2026 across income, software, meals (50%),
# 1099-NEC contractor payouts crossing $2,000, owner draw, and internal transfer.
DEMO_TRANSACTIONS: tuple[dict[str, Any], ...] = (
    {
        "external_id": "demo_acme_tx_01",
        "posted_at": "2026-01-12",
        "counterparty": "Northstar Retail",
        "description": "Brand identity retainer - Jan",
        "amount_cents": 450_000,
        "payment_method": "ach",
        "status": "sent",
        "category": "Income / Client Revenue",
    },
    {
        "external_id": "demo_acme_tx_02",
        "posted_at": "2026-01-18",
        "counterparty": "PixelCloud Hosting",
        "description": "Monthly cloud & design seats",
        "amount_cents": -14_900,
        "payment_method": "debitCardTransaction",
        "status": "sent",
    },
    {
        "external_id": "demo_acme_tx_03",
        "posted_at": "2026-01-24",
        "counterparty": "Harbor Bistro",
        "description": "Client kickoff lunch",
        "amount_cents": -8_450,
        "payment_method": "debitCardTransaction",
        "status": "sent",
        "category": "Business Meals (50%)",
    },
    {
        "external_id": "demo_acme_tx_04",
        "posted_at": "2026-02-05",
        "counterparty": "Jordan Rivera",
        "description": "UX prototyping milestone 1",
        "amount_cents": -125_000,
        "payment_method": "ach",
        "status": "sent",
    },
    {
        "external_id": "demo_acme_tx_05",
        "posted_at": "2026-02-14",
        "counterparty": "Beacon Logistics",
        "description": "Design system sprint",
        "amount_cents": 620_000,
        "payment_method": "ach",
        "status": "sent",
        "category": "Income / Client Revenue",
    },
    {
        "external_id": "demo_acme_tx_06",
        "posted_at": "2026-02-19",
        "counterparty": "PixelCloud Hosting",
        "description": "Monthly cloud & design seats",
        "amount_cents": -14_900,
        "payment_method": "debitCardTransaction",
        "status": "sent",
    },
    {
        "external_id": "demo_acme_tx_07",
        "posted_at": "2026-02-26",
        "counterparty": "Acme Owner Draw",
        "description": "Monthly owner distribution",
        "amount_cents": -150_000,
        "payment_method": "ach",
        "status": "sent",
        "category": "Owner Draw",
    },
    {
        "external_id": "demo_acme_tx_08",
        "posted_at": "2026-03-04",
        "counterparty": "Jordan Rivera",
        "description": "Interactive component build",
        "amount_cents": -110_000,
        "payment_method": "ach",
        "status": "sent",
    },
    {
        "external_id": "demo_acme_tx_09",
        "posted_at": "2026-03-11",
        "counterparty": "Cedar Street Cafe",
        "description": "Prospect discovery coffee",
        "amount_cents": -3_600,
        "payment_method": "debitCardTransaction",
        "status": "sent",
        "category": "Business Meals (50%)",
    },
    {
        "external_id": "demo_acme_tx_10",
        "posted_at": "2026-03-18",
        "counterparty": "Taylor Brooks",
        "description": "Copywriting audit",
        "amount_cents": -85_000,
        "payment_method": "ach",
        "status": "sent",
        "category": "Contractor Services",
    },
    {
        "external_id": "demo_acme_tx_11",
        "posted_at": "2026-03-25",
        "counterparty": "Acme Treasury Reserve",
        "description": "Sweep to savings reserve",
        "amount_cents": -200_000,
        "payment_method": "internalTransfer",
        "status": "sent",
    },
    {
        "external_id": "demo_acme_tx_12",
        "posted_at": "2026-04-06",
        "counterparty": "Summit Outdoor Co.",
        "description": "E-commerce redesign deposit",
        "amount_cents": 380_000,
        "payment_method": "ach",
        "status": "sent",
        "category": "Income / Client Revenue",
    },
)


class DemoSeedConflictError(ValueError):
    """Raised when demo seeding is attempted against a ledger containing non-demo records."""


def _assert_demo_safe_conn(conn) -> None:
    """Verify inside an active BEGIN IMMEDIATE transaction that no non-demo records exist."""
    demo_mid = DEMO_ACCOUNT["mercury_id"]
    demo_tx_mids = tuple(tx["external_id"] for tx in DEMO_TRANSACTIONS)
    tx_placeholders = ",".join("?" for _ in demo_tx_mids)
    expected_rules = {
        (r["pattern"], r["category"], int(bool(r["contractor_1099_eligible"])))
        for r in DEMO_RULES
    }

    non_demo_accounts = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE mercury_id IS NOT ?",
        (demo_mid,),
    ).fetchone()[0]
    non_demo_txs = conn.execute(
        f"""
        SELECT COUNT(*) FROM transactions
        WHERE mercury_id IS NULL
           OR mercury_id NOT IN ({tx_placeholders})
           OR source IS NOT 'demo_seed'
        """,
        demo_tx_mids,
    ).fetchone()[0]
    existing_rules = conn.execute(
        "SELECT pattern, category, contractor_1099_eligible FROM rules"
    ).fetchall()
    non_demo_rules = any(
        (row["pattern"], row["category"], int(bool(row["contractor_1099_eligible"]))) not in expected_rules
        for row in existing_rules
    )
    receipts_count = conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0]
    if non_demo_accounts or non_demo_txs or non_demo_rules or receipts_count:
        raise DemoSeedConflictError(
            "Sample business can only be loaded into an empty ledger (or one containing only sample data). "
            "Existing accounts, transactions, rules, or receipts were left untouched."
        )


def seed_demo_business(store: LedgerStore) -> dict[str, Any]:
    """Atomically and idempotently seed synthetic sample business data in one BEGIN IMMEDIATE transaction.

    Refuses (DemoSeedConflictError -> HTTP 409) when the active ledger contains any non-demo data,
    so real accounts, Mercury transactions, CSV imports, rules, receipts, and balances are never modified.
    """
    now = _utc_now()
    tx_items = [
        {
            "mercury_id": tx["external_id"],
            "account_mercury_id": DEMO_ACCOUNT["mercury_id"],
            "posted_at": tx["posted_at"],
            "amount_cents": tx["amount_cents"],
            "counterparty": tx["counterparty"],
            "description": tx["description"],
            "payment_method": tx["payment_method"],
            "status": tx["status"],
            "source": "demo_seed",
        }
        for tx in DEMO_TRANSACTIONS
    ]
    desired_by_mid = {tx["external_id"]: tx["category"] for tx in DEMO_TRANSACTIONS if tx.get("category")}

    with store._tx() as conn:
        _assert_demo_safe_conn(conn)
        store._upsert_accounts_conn(conn, [DEMO_ACCOUNT], now)
        counts = store._upsert_transactions_conn(conn, tx_items, now)

        rules_applied = 0
        for rule in DEMO_RULES:
            saved = store._add_rule_conn(
                conn,
                rule["pattern"],
                rule["category"],
                contractor_1099_eligible=rule["contractor_1099_eligible"],
                apply_existing=True,
            )
            rules_applied += int(saved.get("applied_count") or 0)

        rows = conn.execute(
            "SELECT id, mercury_id, category, manually_categorized FROM transactions WHERE source = 'demo_seed'"
        ).fetchall()
        for existing in rows:
            desired = desired_by_mid.get(existing["mercury_id"])
            if desired and existing["category"] == "Uncategorized" and not existing["manually_categorized"]:
                store._update_transaction_conn(conn, existing["id"], category=desired)

    return {
        "ok": True,
        "business_name": DEMO_BUSINESS_NAME,
        "accounts_seeded": 1,
        "transactions_seeded": len(DEMO_TRANSACTIONS),
        "rules_seeded": len(DEMO_RULES),
        "inserted": counts["inserted"],
        "updated": counts["updated"],
        "rules_applied": rules_applied,
    }
