"""Atomic SQLite bookkeeping ledger, Schedule C categories, rules, and receipt OCR storage."""

from __future__ import annotations

import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from localscribe.llm_client import scrub_surrogates
from pennledger.mercury_client import amount_to_cents
from pennledger.security import ensure_data_dir, safe_vault_path

_APP_EXPORT_RE = re.compile(r"^[0-9a-f]{16}_.+\.pdf$")

SEED_CATEGORIES: tuple[tuple[str, str, int, int, int, int], ...] = (
    # (name, schedule_c_line, deductible_pct, is_transfer, is_owner_draw, contractor_1099_eligible)
    ("Income / Client Revenue", "Part I, Line 1", 100, 0, 0, 0),
    ("Advertising & Marketing", "Part II, Line 8", 100, 0, 0, 0),
    ("Contractor Services", "Part II, Line 11", 100, 0, 0, 1),
    ("Software & Cloud Hosting", "Part II, Line 18", 100, 0, 0, 0),
    ("Hardware & Equipment", "Part II, Line 18", 100, 0, 0, 0),
    ("Legal & Professional Services", "Part II, Line 17", 100, 0, 0, 1),
    ("Office Supplies", "Part II, Line 18", 100, 0, 0, 0),
    ("Travel", "Part II, Line 24a", 100, 0, 0, 0),
    ("Business Meals (50%)", "Part II, Line 24b", 50, 0, 0, 0),
    ("Bank & Processing Fees", "Part II, Line 27a", 100, 0, 0, 0),
    ("Taxes & Licenses", "Part II, Line 23", 100, 0, 0, 0),
    ("Insurance", "Part II, Line 15", 100, 0, 0, 0),
    ("Owner Draw", "Equity (Excluded)", 0, 0, 1, 0),
    ("Owner Contribution", "Equity (Excluded)", 0, 0, 1, 0),
    ("Internal Transfer", "Transfer (Excluded)", 0, 1, 0, 0),
    ("Uncategorized", "", 100, 0, 0, 0),
)

_AMOUNT_RE = re.compile(r"(?:total|amount|balance\s+due|paid)?\s*\$?\s*(\d{1,3}(?:,\d{3})*\.\d{2}|\d+\.\d{2})", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_US_DATE_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_receipt_fields(ocr_text: str) -> dict[str, Any]:
    """Heuristically extract probable total amount_cents, date, and vendor from receipt OCR text."""
    text = scrub_surrogates(ocr_text or "")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    vendor = lines[0][:120] if lines else ""

    receipt_date = ""
    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        receipt_date = m_iso.group(1)
    else:
        m_us = _US_DATE_RE.search(text)
        if m_us:
            mo, da, yr = int(m_us.group(1)), int(m_us.group(2)), int(m_us.group(3))
            if 1 <= mo <= 12 and 1 <= da <= 31:
                receipt_date = f"{yr:04d}-{mo:02d}-{da:02d}"

    amount_cents: int | None = None
    # Prefer lines mentioning "total" / "amount due" / "paid", picking the last such hit.
    candidates: list[int] = []
    for ln in lines:
        if re.search(r"total|amount\s+due|grand\s+total|paid", ln, re.IGNORECASE):
            for m in _AMOUNT_RE.finditer(ln):
                try:
                    candidates.append(amount_to_cents(m.group(1)))
                except ValueError:
                    pass
    if candidates:
        amount_cents = max(candidates)
    else:
        all_amts: list[int] = []
        for m in _AMOUNT_RE.finditer(text):
            try:
                val = amount_to_cents(m.group(1))
                if 0 < val <= 10_000_000:
                    all_amts.append(val)
            except ValueError:
                pass
        if all_amts:
            amount_cents = max(all_amts)

    return {"vendor": vendor, "receipt_date": receipt_date, "amount_cents": amount_cents}


class LedgerStore:
    def __init__(self, data_dir: Path | None = None, *, db_name: str = "pennledger.sqlite3") -> None:
        self.data_dir = ensure_data_dir(data_dir)
        self.db_path = safe_vault_path(self.data_dir, db_name, subdir="db")
        self._init_schema()
        self.sweep_stale_exports()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA secure_delete = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS categories (
                    name TEXT PRIMARY KEY,
                    schedule_c_line TEXT NOT NULL DEFAULT '',
                    deductible_pct INTEGER NOT NULL DEFAULT 100,
                    is_transfer INTEGER NOT NULL DEFAULT 0,
                    is_owner_draw INTEGER NOT NULL DEFAULT 0,
                    contractor_1099_eligible INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS accounts (
                    mercury_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    account_type TEXT NOT NULL DEFAULT 'checking',
                    status TEXT NOT NULL DEFAULT 'active',
                    current_balance_cents INTEGER NOT NULL DEFAULT 0,
                    available_balance_cents INTEGER NOT NULL DEFAULT 0,
                    last4 TEXT NOT NULL DEFAULT '',
                    synced_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS transactions (
                    id TEXT PRIMARY KEY,
                    mercury_id TEXT NOT NULL UNIQUE,
                    csv_id TEXT,
                    account_mercury_id TEXT NOT NULL DEFAULT '',
                    posted_at TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    counterparty TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    payment_method TEXT NOT NULL DEFAULT 'other',
                    status TEXT NOT NULL DEFAULT 'posted',
                    source TEXT NOT NULL DEFAULT 'csv_import',
                    category TEXT NOT NULL DEFAULT 'Uncategorized',
                    schedule_c_line TEXT NOT NULL DEFAULT '',
                    deductible_pct INTEGER NOT NULL DEFAULT 100,
                    is_transfer INTEGER NOT NULL DEFAULT 0,
                    is_owner_draw INTEGER NOT NULL DEFAULT 0,
                    contractor_1099_eligible INTEGER NOT NULL DEFAULT 0,
                    manually_categorized INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rules (
                    id TEXT PRIMARY KEY,
                    pattern TEXT NOT NULL UNIQUE,
                    category TEXT NOT NULL,
                    contractor_1099_eligible INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    image_relpath TEXT NOT NULL,
                    ocr_text TEXT NOT NULL DEFAULT '',
                    ocr_engine TEXT NOT NULL DEFAULT '',
                    ocr_notes TEXT NOT NULL DEFAULT '',
                    vendor TEXT NOT NULL DEFAULT '',
                    receipt_date TEXT NOT NULL DEFAULT '',
                    amount_cents INTEGER,
                    matched_transaction_id TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(matched_transaction_id) REFERENCES transactions(id) ON DELETE SET NULL
                );
                """
            )
            tx_cols = {r["name"] for r in conn.execute("PRAGMA table_info(transactions)").fetchall()}
            if "csv_id" not in tx_cols:
                conn.execute("ALTER TABLE transactions ADD COLUMN csv_id TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_tx_csv_id ON transactions(csv_id) WHERE csv_id IS NOT NULL"
            )
            for cat in SEED_CATEGORIES:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO categories
                    (name, schedule_c_line, deductible_pct, is_transfer, is_owner_draw, contractor_1099_eligible)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    cat,
                )

    def sweep_stale_exports(self, *, max_age_s: float = 3600.0) -> int:
        exports_dir = self.data_dir / "exports"
        removed = 0
        cutoff = time.time() - max_age_s
        if exports_dir.exists():
            for child in list(exports_dir.iterdir()):
                if not child.is_file() or not _APP_EXPORT_RE.fullmatch(child.name):
                    continue
                try:
                    if child.stat().st_mtime <= cutoff:
                        child.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    pass
        return removed

    def list_categories(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM categories ORDER BY name ASC").fetchall()
        return [dict(r) for r in rows]

    def _category_meta(self, conn: sqlite3.Connection, category: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM categories WHERE name = ?", (category,)).fetchone()
        if not row:
            raise ValueError(f"Unknown category: {category!r}")
        return dict(row)

    def _upsert_accounts_conn(self, conn: sqlite3.Connection, accounts: list[dict[str, Any]], now: str) -> None:
        for a in accounts:
            conn.execute(
                """
                INSERT INTO accounts (mercury_id, name, account_type, status, current_balance_cents, available_balance_cents, last4, synced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mercury_id) DO UPDATE SET
                    name = excluded.name,
                    account_type = excluded.account_type,
                    status = excluded.status,
                    current_balance_cents = excluded.current_balance_cents,
                    available_balance_cents = excluded.available_balance_cents,
                    last4 = excluded.last4,
                    synced_at = excluded.synced_at
                """,
                (
                    str(a["mercury_id"])[:80],
                    scrub_surrogates(str(a.get("name") or "Account"))[:120],
                    scrub_surrogates(str(a.get("account_type") or "checking"))[:40],
                    scrub_surrogates(str(a.get("status") or "active"))[:40],
                    int(a.get("current_balance_cents") or 0),
                    int(a.get("available_balance_cents") or 0),
                    scrub_surrogates(str(a.get("last4") or ""))[-4:],
                    now,
                ),
            )

    def upsert_accounts(self, accounts: list[dict[str, Any]]) -> int:
        now = _utc_now()
        with self._tx() as conn:
            self._upsert_accounts_conn(conn, accounts, now)
        return len(accounts)

    def sync_mercury_batch(self, accounts: list[dict[str, Any]], items: list[dict[str, Any]]) -> dict[str, int]:
        """Atomically persist synced Mercury accounts and transactions in one SQLite transaction."""
        now = _utc_now()
        with self._tx() as conn:
            self._upsert_accounts_conn(conn, accounts, now)
            tx_counts = self._upsert_transactions_conn(conn, items, now)
        return {"accounts_synced": len(accounts), **tx_counts}

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY name ASC").fetchall()
        return [dict(r) for r in rows]

    def _match_rule(self, conn: sqlite3.Connection, counterparty: str, description: str) -> dict[str, Any] | None:
        hay = f"{counterparty} {description}".lower()
        rules = conn.execute("SELECT * FROM rules ORDER BY length(pattern) DESC, created_at ASC").fetchall()
        for r in rules:
            pat = str(r["pattern"]).lower().strip()
            if pat and pat in hay:
                return dict(r)
        return None

    def _upsert_transactions_conn(
        self, conn: sqlite3.Connection, items: list[dict[str, Any]], now: str
    ) -> dict[str, int]:
        inserted = 0
        updated = 0
        claimed_ids: set[str] = set()

        def _norm_item(item: dict[str, Any]) -> dict[str, Any]:
            return {
                "mid": scrub_surrogates(str(item["mercury_id"]))[:100],
                "cp": scrub_surrogates(str(item.get("counterparty") or "Unknown"))[:160],
                "desc": scrub_surrogates(str(item.get("description") or ""))[:400],
                "posted_at": str(item.get("posted_at") or "")[:10],
                "amt_cents": int(item["amount_cents"]),
                "method": str(item.get("payment_method") or "other")[:40],
                "status": str(item.get("status") or "posted")[:30],
                "source": str(item.get("source") or "csv_import")[:30],
                "acct_mid": scrub_surrogates(str(item.get("account_mercury_id") or ""))[:80],
            }

        def _maybe_transfer_upgrade(row_id: str, manually_cat: int, cur_cat: str, method: str) -> None:
            m = method.lower()
            if not manually_cat and cur_cat == "Uncategorized" and ("internaltransfer" in m or "treasurytransfer" in m):
                tm = self._category_meta(conn, "Internal Transfer")
                conn.execute(
                    """
                    UPDATE transactions
                    SET category = ?, schedule_c_line = ?, deductible_pct = ?, is_transfer = ?,
                        is_owner_draw = ?, contractor_1099_eligible = 0
                    WHERE id = ?
                    """,
                    (tm["name"], tm["schedule_c_line"], int(tm["deductible_pct"]), int(tm["is_transfer"]), int(tm["is_owner_draw"]), row_id),
                )

        normed_raw = [_norm_item(it) for it in items]
        # R3-B1: dedupe within-batch repeated mercury_id (last copy wins) before Pass 1/2/3.
        deduped: dict[str, dict[str, Any]] = {}
        for n in normed_raw:
            deduped[n["mid"]] = n
        normed = list(deduped.values())
        unmatched: list[dict[str, Any]] = []

        # Pass 1: exact mercury_id or previously recorded csv_id (strictly idempotent).
        for n in normed:
            existing = conn.execute(
                "SELECT id, source, manually_categorized, category FROM transactions WHERE mercury_id = ?",
                (n["mid"],),
            ).fetchone()
            if existing:
                if (existing["source"] == "demo_seed" or n["source"] == "demo_seed") and existing["source"] != n["source"]:
                    raise ValueError(
                        f"Cross-source mercury_id collision on {n['mid']!r} between {existing['source']!r} and {n['source']!r}; refusing overwrite."
                    )
                claimed_ids.add(existing["id"])
                if n["source"] == "csv_import" and existing["source"] == "mercury_api":
                    conn.execute(
                        "UPDATE transactions SET description = CASE WHEN description = '' THEN ? ELSE description END WHERE id = ?",
                        (n["desc"], existing["id"]),
                    )
                else:
                    # R3-B2: promote source to mercury_api when authoritative API row matches an explicit-ID CSV row.
                    new_source = "mercury_api" if n["source"] == "mercury_api" else existing["source"]
                    conn.execute(
                        """
                        UPDATE transactions
                        SET account_mercury_id = ?, posted_at = ?, amount_cents = ?, counterparty = ?,
                            description = ?, payment_method = ?, status = ?, source = ?
                        WHERE id = ?
                        """,
                        (n["acct_mid"], n["posted_at"], n["amt_cents"], n["cp"], n["desc"], n["method"], n["status"], new_source, existing["id"]),
                    )
                    _maybe_transfer_upgrade(existing["id"], existing["manually_categorized"], existing["category"], n["method"])
                updated += 1
                continue

            if n["source"] == "csv_import":
                by_csv = conn.execute(
                    "SELECT id FROM transactions WHERE csv_id = ?",
                    (n["mid"],),
                ).fetchone()
                if by_csv:
                    claimed_ids.add(by_csv["id"])
                    # Never let a CSV re-import overwrite an authoritative API row's status.
                    conn.execute(
                        "UPDATE transactions SET description = CASE WHEN description = '' THEN ? ELSE description END WHERE id = ?",
                        (n["desc"], by_csv["id"]),
                    )
                    updated += 1
                    continue
            unmatched.append(n)

        # Pass 2: 1-to-1 cross-source reconciliation — exact-status pairs FIRST, then remaining leftovers.
        # Only reconcile authoritative mercury_api <-> csv_import rows; never reconcile synthetic sources (e.g. demo_seed).
        reconcilable = [n for n in unmatched if n["source"] in ("mercury_api", "csv_import")]
        non_reconcilable = [n for n in unmatched if n["source"] not in ("mercury_api", "csv_import")]

        def _find_candidate(n: dict[str, Any], *, require_same_status: bool):
            opp_source = "csv_import" if n["source"] == "mercury_api" else "mercury_api"
            extra = "AND lower(status) = ?" if require_same_status else ""
            params: list[Any] = [opp_source, n["posted_at"], n["amt_cents"]]
            if require_same_status:
                params.append(n["status"].lower())
            rows = conn.execute(
                f"""
                SELECT id, counterparty, manually_categorized, category, csv_id FROM transactions
                WHERE source = ? AND posted_at = ? AND amount_cents = ?
                  AND (source = 'csv_import' OR csv_id IS NULL) {extra}
                ORDER BY created_at ASC, rowid ASC
                """,
                params,
            ).fetchall()
            target_cp = n["cp"].casefold()
            for r in rows:
                if r["id"] not in claimed_ids and str(r["counterparty"] or "").casefold() == target_cp:
                    return r
            return None

        def _reconcile_match(n: dict[str, Any], match) -> None:
            claimed_ids.add(match["id"])
            if n["source"] == "mercury_api":
                # Upgrade CSV row to authoritative API row, keeping original CSV ID in csv_id.
                old_csv_id_row = conn.execute("SELECT mercury_id FROM transactions WHERE id = ?", (match["id"],)).fetchone()
                old_csv_id = old_csv_id_row["mercury_id"] if old_csv_id_row else None
                conn.execute(
                    """
                    UPDATE transactions
                    SET mercury_id = ?, csv_id = ?, account_mercury_id = ?, source = 'mercury_api',
                        payment_method = ?, status = ?, description = CASE WHEN description = '' THEN ? ELSE description END
                    WHERE id = ?
                    """,
                    (n["mid"], old_csv_id, n["acct_mid"], n["method"], n["status"], n["desc"], match["id"]),
                )
                _maybe_transfer_upgrade(match["id"], match["manually_categorized"], match["category"], n["method"])
            else:
                # Bind CSV fingerprint to API row without overwriting API status.
                conn.execute(
                    """
                    UPDATE transactions
                    SET csv_id = ?, description = CASE WHEN description = '' THEN ? ELSE description END
                    WHERE id = ?
                    """,
                    (n["mid"], n["desc"], match["id"]),
                )

        still_unmatched: list[dict[str, Any]] = []
        for n in reconcilable:
            cand = _find_candidate(n, require_same_status=True)
            if cand is not None:
                _reconcile_match(n, cand)
                updated += 1
            else:
                still_unmatched.append(n)

        to_insert: list[dict[str, Any]] = list(non_reconcilable)
        for n in still_unmatched:
            cand = _find_candidate(n, require_same_status=False)
            if cand is not None:
                _reconcile_match(n, cand)
                updated += 1
            else:
                to_insert.append(n)

        # Pass 3: genuinely new rows.
        for n in to_insert:
            rule = self._match_rule(conn, n["cp"], n["desc"])
            method_norm = n["method"].lower()
            if rule:
                cat_meta = self._category_meta(conn, rule["category"])
                cat_name = cat_meta["name"]
                c_1099 = int(bool(rule["contractor_1099_eligible"]) or bool(cat_meta["contractor_1099_eligible"]))
            elif "internaltransfer" in method_norm or "treasurytransfer" in method_norm:
                cat_meta = self._category_meta(conn, "Internal Transfer")
                cat_name = cat_meta["name"]
                c_1099 = 0
            else:
                cat_name = "Uncategorized"
                cat_meta = self._category_meta(conn, cat_name)
                c_1099 = 0

            tx_id = uuid.uuid4().hex[:16]
            claimed_ids.add(tx_id)
            conn.execute(
                """
                INSERT INTO transactions (
                    id, mercury_id, csv_id, account_mercury_id, posted_at, amount_cents, counterparty, description,
                    payment_method, status, source, category, schedule_c_line, deductible_pct,
                    is_transfer, is_owner_draw, contractor_1099_eligible, manually_categorized, notes, created_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?)
                """,
                (
                    tx_id,
                    n["mid"],
                    n["acct_mid"],
                    n["posted_at"],
                    n["amt_cents"],
                    n["cp"],
                    n["desc"],
                    n["method"],
                    n["status"],
                    n["source"],
                    cat_name,
                    cat_meta["schedule_c_line"],
                    int(cat_meta["deductible_pct"]),
                    int(cat_meta["is_transfer"]),
                    int(cat_meta["is_owner_draw"]),
                    c_1099,
                    now,
                ),
            )
            inserted += 1
        return {"inserted": inserted, "updated": updated}

    def upsert_transactions(self, items: list[dict[str, Any]]) -> dict[str, int]:
        now = _utc_now()
        with self._tx() as conn:
            return self._upsert_transactions_conn(conn, items, now)

    def list_transactions(self, *, year: int | None = None, category: str | None = None, q: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if year is not None:
            clauses.append("posted_at LIKE ?")
            params.append(f"{int(year):04d}-%")
        if category:
            clauses.append("category = ?")
            params.append(category)
        if q:
            like = f"%{q.strip().lower()}%"
            clauses.append("(lower(counterparty) LIKE ? OR lower(description) LIKE ? OR lower(notes) LIKE ?)")
            params.extend([like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM transactions {where} ORDER BY posted_at DESC, created_at DESC",
                params,
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in ("is_transfer", "is_owner_draw", "contractor_1099_eligible", "manually_categorized"):
                d[k] = bool(d.get(k))
            out.append(d)
        return out

    def _update_transaction_conn(
        self,
        conn: sqlite3.Connection,
        tx_id: str,
        *,
        category: str,
        contractor_1099_eligible: bool | None = None,
        notes: str | None = None,
    ) -> dict[str, Any] | None:
        cur_row = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if not cur_row:
            return None
        cat_meta = self._category_meta(conn, category)
        c_1099 = (
            int(contractor_1099_eligible)
            if contractor_1099_eligible is not None
            else int(cat_meta["contractor_1099_eligible"])
        )
        new_notes = scrub_surrogates(notes)[:500] if notes is not None else cur_row["notes"]
        conn.execute(
            """
            UPDATE transactions
            SET category = ?, schedule_c_line = ?, deductible_pct = ?, is_transfer = ?,
                is_owner_draw = ?, contractor_1099_eligible = ?, manually_categorized = 1, notes = ?
            WHERE id = ?
            """,
            (
                cat_meta["name"],
                cat_meta["schedule_c_line"],
                int(cat_meta["deductible_pct"]),
                int(cat_meta["is_transfer"]),
                int(cat_meta["is_owner_draw"]),
                c_1099,
                new_notes,
                tx_id,
            ),
        )
        updated = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        d = dict(updated)
        for k in ("is_transfer", "is_owner_draw", "contractor_1099_eligible", "manually_categorized"):
            d[k] = bool(d.get(k))
        return d

    def update_transaction(
        self,
        tx_id: str,
        *,
        category: str,
        contractor_1099_eligible: bool | None = None,
        notes: str | None = None,
    ) -> dict[str, Any] | None:
        with self._tx() as conn:
            return self._update_transaction_conn(
                conn,
                tx_id,
                category=category,
                contractor_1099_eligible=contractor_1099_eligible,
                notes=notes,
            )

    def _add_rule_conn(
        self,
        conn: sqlite3.Connection,
        pattern: str,
        category: str,
        *,
        contractor_1099_eligible: bool = False,
        apply_existing: bool = True,
    ) -> dict[str, Any]:
        clean_pat = scrub_surrogates(pattern).strip()[:120]
        if len(clean_pat) < 2:
            raise ValueError("Rule pattern must be at least 2 characters.")
        cat_meta = self._category_meta(conn, category)
        rid = uuid.uuid4().hex[:16]
        now = _utc_now()
        conn.execute(
            """
            INSERT INTO rules (id, pattern, category, contractor_1099_eligible, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(pattern) DO UPDATE SET
                category = excluded.category,
                contractor_1099_eligible = excluded.contractor_1099_eligible
            """,
            (rid, clean_pat, cat_meta["name"], int(contractor_1099_eligible), now),
        )
        row = conn.execute("SELECT * FROM rules WHERE pattern = ?", (clean_pat,)).fetchone()
        applied = 0
        if apply_existing:
            like = f"%{clean_pat.lower()}%"
            c_1099 = int(bool(contractor_1099_eligible) or bool(cat_meta["contractor_1099_eligible"]))
            cur = conn.execute(
                """
                UPDATE transactions
                SET category = ?, schedule_c_line = ?, deductible_pct = ?, is_transfer = ?,
                    is_owner_draw = ?, contractor_1099_eligible = ?
                WHERE manually_categorized = 0
                  AND (lower(counterparty) LIKE ? OR lower(description) LIKE ?)
                """,
                (
                    cat_meta["name"],
                    cat_meta["schedule_c_line"],
                    int(cat_meta["deductible_pct"]),
                    int(cat_meta["is_transfer"]),
                    int(cat_meta["is_owner_draw"]),
                    c_1099,
                    like,
                    like,
                ),
            )
            applied = cur.rowcount
        out = dict(row)
        out["contractor_1099_eligible"] = bool(out["contractor_1099_eligible"])
        out["applied_count"] = applied
        return out

    def add_rule(self, pattern: str, category: str, *, contractor_1099_eligible: bool = False, apply_existing: bool = True) -> dict[str, Any]:
        with self._tx() as conn:
            return self._add_rule_conn(
                conn,
                pattern,
                category,
                contractor_1099_eligible=contractor_1099_eligible,
                apply_existing=apply_existing,
            )

    def list_rules(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM rules ORDER BY pattern ASC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["contractor_1099_eligible"] = bool(d["contractor_1099_eligible"])
            out.append(d)
        return out

    def delete_rule(self, rule_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
            return cur.rowcount > 0

    def add_receipt(
        self,
        *,
        receipt_id: str,
        title: str,
        original_filename: str,
        image_relpath: str,
        ocr_text: str,
        ocr_engine: str,
        ocr_notes: str,
        vendor: str = "",
        receipt_date: str = "",
        amount_cents: int | None = None,
    ) -> dict[str, Any]:
        parsed = parse_receipt_fields(ocr_text)
        now = _utc_now()
        clean_title = scrub_surrogates(title.strip() or Path(original_filename).stem or "Receipt")[:120]
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO receipts (
                    id, title, original_filename, image_relpath, ocr_text, ocr_engine, ocr_notes,
                    vendor, receipt_date, amount_cents, matched_transaction_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    receipt_id,
                    clean_title,
                    scrub_surrogates(original_filename)[:180],
                    image_relpath,
                    scrub_surrogates(ocr_text),
                    scrub_surrogates(ocr_engine)[:80],
                    scrub_surrogates(ocr_notes)[:400],
                    scrub_surrogates(vendor or parsed["vendor"])[:120],
                    (receipt_date or parsed["receipt_date"])[:10],
                    amount_cents if amount_cents is not None else parsed["amount_cents"],
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        return dict(row)

    def list_receipts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM receipts ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def get_receipt(self, receipt_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        return dict(row) if row else None

    def match_receipt(self, receipt_id: str, transaction_id: str | None) -> dict[str, Any] | None:
        with self._tx() as conn:
            if transaction_id is not None:
                tx = conn.execute("SELECT id FROM transactions WHERE id = ?", (transaction_id,)).fetchone()
                if not tx:
                    raise ValueError("Transaction not found.")
            cur = conn.execute(
                "UPDATE receipts SET matched_transaction_id = ? WHERE id = ?",
                (transaction_id, receipt_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
        return dict(row)

    def remove_receipt_dir(self, receipt_id: str) -> list[str]:
        warnings: list[str] = []
        rdir = safe_vault_path(self.data_dir, receipt_id, subdir="receipts")
        if rdir.exists():
            for child in list(rdir.iterdir()):
                if child.is_file() or child.is_symlink():
                    try:
                        child.unlink(missing_ok=True)
                    except OSError as exc:
                        warnings.append(f"Could not remove {child.name}: {exc}")
            try:
                if rdir.exists():
                    rdir.rmdir()
            except OSError as exc:
                warnings.append(f"Could not remove receipt folder: {exc}")
        return warnings

    def delete_receipt(self, receipt_id: str) -> dict[str, Any]:
        rec = self.get_receipt(receipt_id)
        if not rec:
            return {"deleted": False, "not_found": True, "warnings": []}
        warnings = self.remove_receipt_dir(receipt_id)
        if warnings:
            return {"deleted": False, "not_found": False, "warnings": warnings}
        with self._tx() as conn:
            exists = conn.execute("SELECT 1 FROM receipts WHERE id = ?", (receipt_id,)).fetchone()
            if not exists:
                return {"deleted": False, "not_found": True, "warnings": []}
            conn.execute("DELETE FROM receipts WHERE id = ?", (receipt_id,))
        with self._connect() as conn:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error as exc:
                warnings.append(f"WAL checkpoint skipped: {exc}")
        return {"deleted": True, "not_found": False, "warnings": warnings}
