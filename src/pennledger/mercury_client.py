"""Strictly read-only Mercury Bank API v1 client (GET-only) + offline CSV importer."""

from __future__ import annotations

import csv
import hashlib
import io
import re
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

import httpx

from localscribe.llm_client import scrub_surrogates
from pennledger.security import (
    DEFAULT_MERCURY_BASE_URL,
    LocalOnlyViolationError,
    redact_secrets,
    validate_mercury_base_url,
    validate_token_value,
)

_MAX_PAGES = 20
_DEFAULT_PAGE_LIMIT = 200
_MAX_ABS_DOLLARS = Decimal("100000000000")
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_SAFE_METHOD_RE = re.compile(r"[^a-zA-Z0-9_-]+")
VALID_BANK_FORMATS = frozenset({"auto", "mercury", "chase", "relay", "amex", "bofa", "stripe", "generic"})


def amount_to_cents(value: Any) -> int:
    """Convert a dollar string/Decimal/number strictly via Decimal into integer cents (never float math)."""
    if value is None:
        raise ValueError("Missing transaction amount.")
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid currency amount.")
    raw = str(value).strip()
    if not raw:
        raise ValueError("Empty transaction amount.")
    neg = False
    if raw.startswith("(") and raw.endswith(")"):
        neg = True
        raw = raw[1:-1].strip()
    cleaned = raw.replace("$", "").replace(",", "").strip()
    if cleaned.startswith("+"):
        cleaned = cleaned[1:].strip()
    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid currency amount: {value!r}") from exc
    if not dec.is_finite() or abs(dec) > _MAX_ABS_DOLLARS:
        raise ValueError(f"Out-of-range or non-finite currency amount: {value!r}")
    if neg:
        dec = -abs(dec)
    try:
        return int((dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError(f"Currency precision error for amount: {value!r}") from exc


def format_cents(cents: int) -> str:
    """Format signed integer cents as human-readable USD string (e.g. -$123.45)."""
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(int(cents)), 100)
    return f"{sign}${whole:,}.{frac:02d}"


def _normalize_date(raw: str) -> str:
    """Parse YYYY-MM-DD, ISO timestamps, MM-DD-YYYY, and MM/DD/YYYY into validated YYYY-MM-DD (or '')."""
    s = scrub_surrogates(str(raw or "")).strip()
    if not s:
        return ""
    candidate = s.split("T", 1)[0].split(" ", 1)[0]
    iso = ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
        iso = candidate
    else:
        m_us = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", candidate)
        if m_us:
            mo, da, yr = int(m_us.group(1)), int(m_us.group(2)), int(m_us.group(3))
            iso = f"{yr:04d}-{mo:02d}-{da:02d}"
    if not iso:
        return ""
    try:
        date.fromisoformat(iso)
        return iso
    except ValueError:
        return ""


class MercuryReadOnlyError(RuntimeError):
    """Raised when Mercury API calls fail or a non-GET HTTP method is attempted."""


class MercuryClient:
    """GET-only Mercury Bank API v1 client with trust_env=False, no redirects, and token redaction."""

    def __init__(
        self,
        token: str,
        *,
        base_url: str = DEFAULT_MERCURY_BASE_URL,
        timeout_s: float = 20.0,
    ) -> None:
        self._token = validate_token_value(token)
        self.base_url = validate_mercury_base_url(base_url)
        self.timeout_s = max(3.0, min(60.0, float(timeout_s)))
        self.last_sync_truncated = False

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        verb = (method or "").upper().strip()
        if verb != "GET":
            raise MercuryReadOnlyError(f"PennLedger MercuryClient is strictly read-only; refused HTTP {verb}.")
        if not path.startswith("/") or ".." in path or "://" in path:
            raise LocalOnlyViolationError(f"Invalid Mercury API path: {path!r}")
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": "PennLedger/0.1 (local read-only)",
        }
        try:
            with httpx.Client(timeout=self.timeout_s, follow_redirects=False, trust_env=False) as client:
                resp = client.request("GET", url, headers=headers, params=params)
                if 300 <= resp.status_code < 400:
                    raise MercuryReadOnlyError(f"Refused redirect (HTTP {resp.status_code}) from Mercury API.")
                if resp.status_code >= 400:
                    detail = redact_secrets(resp.text, self._token)[:240]
                    raise MercuryReadOnlyError(f"Mercury API HTTP {resp.status_code}: {detail}")
                data = resp.json()
        except MercuryReadOnlyError:
            raise
        except Exception as exc:
            raise MercuryReadOnlyError(
                f"Mercury API request failed: {redact_secrets(str(exc), self._token)[:220]}"
            ) from exc
        if not isinstance(data, dict):
            raise MercuryReadOnlyError("Mercury API returned unexpected non-object JSON.")
        return data

    def list_accounts(self) -> list[dict[str, Any]]:
        payload = self._request("GET", "/accounts")
        raw_accounts = payload.get("accounts")
        if not isinstance(raw_accounts, list):
            return []
        out: list[dict[str, Any]] = []
        try:
            for a in raw_accounts:
                if not isinstance(a, dict) or not a.get("id"):
                    continue
                cur_val = 0 if a.get("currentBalance") is None else a.get("currentBalance")
                avail_val = cur_val if a.get("availableBalance") is None else a.get("availableBalance")
                out.append(
                    {
                        "mercury_id": scrub_surrogates(str(a["id"]))[:80],
                        "name": scrub_surrogates(str(a.get("name") or "Mercury Account"))[:120],
                        "account_type": scrub_surrogates(str(a.get("kind") or a.get("type") or "checking"))[:40],
                        "status": scrub_surrogates(str(a.get("status") or "active"))[:40],
                        "current_balance_cents": amount_to_cents(cur_val),
                        "available_balance_cents": amount_to_cents(avail_val),
                        "last4": scrub_surrogates(str(a.get("accountNumber") or ""))[-4:],
                    }
                )
        except ValueError as exc:
            raise MercuryReadOnlyError(f"Malformed Mercury account payload: {redact_secrets(str(exc), self._token)[:160]}") from exc
        return out

    def list_transactions(
        self,
        *,
        account_id: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int = _DEFAULT_PAGE_LIMIT,
        max_pages: int = _MAX_PAGES,
    ) -> list[dict[str, Any]]:
        if account_id is not None:
            if not _ACCOUNT_ID_RE.fullmatch(account_id):
                raise LocalOnlyViolationError(f"Invalid Mercury account ID: {account_id!r}")
            path = f"/account/{account_id}/transactions"
        else:
            path = "/transactions"

        page_limit = max(1, min(500, int(limit)))
        pages_cap = max(1, min(_MAX_PAGES, int(max_pages)))
        offset = 0
        results: list[dict[str, Any]] = []
        self.last_sync_truncated = False

        for page_idx in range(pages_cap):
            params: dict[str, Any] = {"limit": page_limit, "offset": offset}
            if start:
                norm_s = _normalize_date(start)
                if not norm_s:
                    raise LocalOnlyViolationError(f"Invalid start date: {start!r}")
                params["start"] = norm_s
            if end:
                norm_e = _normalize_date(end)
                if not norm_e:
                    raise LocalOnlyViolationError(f"Invalid end date: {end!r}")
                params["end"] = norm_e
            payload = self._request("GET", path, params=params)
            batch = payload.get("transactions")
            if not isinstance(batch, list) or not batch:
                break
            try:
                for tx in batch:
                    if not isinstance(tx, dict) or not tx.get("id"):
                        continue
                    results.append(_normalize_api_tx(tx, fallback_account_id=account_id or ""))
            except ValueError as exc:
                raise MercuryReadOnlyError(
                    f"Malformed Mercury transaction payload: {redact_secrets(str(exc), self._token)[:160]}"
                ) from exc
            if len(batch) < page_limit:
                break
            if page_idx == pages_cap - 1:
                self.last_sync_truncated = True
            offset += len(batch)
        return results

    def list_account_statements(self, account_id: str) -> list[dict[str, Any]]:
        if not _ACCOUNT_ID_RE.fullmatch(account_id or ""):
            raise LocalOnlyViolationError(f"Invalid Mercury account ID: {account_id!r}")
        payload = self._request("GET", f"/account/{account_id}/statements")
        items = payload.get("statements")
        return items if isinstance(items, list) else []


def _normalize_api_tx(tx: dict[str, Any], *, fallback_account_id: str = "") -> dict[str, Any]:
    tx_id = scrub_surrogates(str(tx["id"]))[:100]
    acct_id = scrub_surrogates(str(tx.get("accountId") or fallback_account_id or "unknown"))[:80]
    posted = _normalize_date(str(tx.get("postedAt") or tx.get("createdAt") or ""))
    if not posted:
        raise ValueError(f"Transaction {tx_id} missing valid postedAt/createdAt date.")
    counterparty = scrub_surrogates(str(tx.get("counterpartyName") or tx.get("counterpartyNickname") or "Unknown"))[:160]
    note = scrub_surrogates(str(tx.get("bankDescription") or tx.get("note") or tx.get("externalMemo") or ""))[:400]
    kind = _SAFE_METHOD_RE.sub("", str(tx.get("kind") or "other")).lower()[:40] or "other"
    status = scrub_surrogates(str(tx.get("status") or "sent")).lower()[:30]
    return {
        "mercury_id": tx_id,
        "account_mercury_id": acct_id,
        "posted_at": posted,
        "amount_cents": amount_to_cents(tx.get("amount")),
        "counterparty": counterparty,
        "description": note,
        "payment_method": kind,
        "status": status,
        "source": "mercury_api",
    }


def _detect_header_and_format(lines: list[str], requested_fmt: str) -> tuple[int, list[str], str]:
    """Scan up to 15 leading lines (handles BofA summary rows) and auto-detect bank format from headers."""
    date_keys = {
        "date (utc)", "posted date", "posting date", "post date", "transaction date",
        "trans. date", "created date (utc)", "created (utc)", "created", "date", "timestamp",
    }
    amt_keys = {
        "amount", "amount (usd)", "total", "net", "usd amount",
        "debit", "withdrawal", "withdrawals", "outflow", "money out",
        "credit", "deposit", "deposits", "inflow", "money in",
    }
    header_idx = 0
    best_headers: list[str] = []
    for idx, line in enumerate(lines[:15]):
        if not line.strip():
            continue
        parsed = next(csv.reader([line]), [])
        norm = {re.sub(r"\s+", " ", (h or "").strip().lower()) for h in parsed}
        if (norm & date_keys) and (norm & amt_keys):
            header_idx = idx
            best_headers = parsed
            break
    if not best_headers:
        header_idx = 0
        best_headers = next(csv.reader([lines[0]]), []) if lines else []
    norm_set = {re.sub(r"\s+", " ", (h or "").strip().lower()) for h in best_headers}
    if requested_fmt != "auto":
        return header_idx, best_headers, requested_fmt
    if "date (utc)" in norm_set and (norm_set & {"bank description", "mercury id", "source account", "payment method"}):
        return header_idx, best_headers, "mercury"
    if "posting date" in norm_set and "details" in norm_set:
        return header_idx, best_headers, "chase"
    if "transaction date" in norm_set and "post date" in norm_set and "type" in norm_set:
        return header_idx, best_headers, "chase"
    if "extended details" in norm_set or "appears on your statement as" in norm_set or "card member" in norm_set:
        return header_idx, best_headers, "amex"
    if "running bal." in norm_set:
        return header_idx, best_headers, "bofa"
    if "created (utc)" in norm_set or "created date (utc)" in norm_set:
        return header_idx, best_headers, "stripe"
    if "payee" in norm_set and "description" in norm_set:
        return header_idx, best_headers, "relay"
    return header_idx, best_headers, "generic"


def parse_bank_csv(
    raw_bytes: bytes,
    *,
    account_label: str = "Bank CSV Import",
    bank_format: str = "auto",
    invert_sign: bool | None = None,
) -> list[dict[str, Any]]:
    """Parse Mercury or generic US bank/card CSV exports (exact Decimal cents, split Debit/Credit, ID namespacing)."""
    fmt = (bank_format or "auto").strip().lower()
    if fmt not in VALID_BANK_FORMATS:
        raise ValueError(f"Unsupported bank_format {bank_format!r}. Allowed: {', '.join(sorted(VALID_BANK_FORMATS))}.")
    if not raw_bytes:
        raise ValueError("CSV file is empty.")
    if len(raw_bytes) > 20 * 1024 * 1024:
        raise ValueError("CSV exceeds 20 MB safety limit.")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("CSV must be UTF-8 encoded.") from exc

    date_aliases = (
        "date (utc)",
        "posted date",
        "posting date",
        "post date",
        "transaction date",
        "trans. date",
        "created date (utc)",
        "created (utc)",
        "created",
        "date",
        "timestamp",
    )
    amount_aliases = ("amount", "amount (usd)", "total", "net", "usd amount")
    debit_aliases = ("debit", "withdrawal", "withdrawals", "outflow", "money out")
    credit_aliases = ("credit", "deposit", "deposits", "inflow", "money in")
    memo_aliases = ("bank description", "extended details", "note", "memo", "reference")
    method_aliases = ("payment method", "kind", "type", "transaction type", "source")
    direction_aliases = ("debit/credit", "dr/cr", "credit debit indicator", "transaction type", "details", "type")
    id_aliases = ("transaction id", "mercury id", "id")

    try:
        raw_lines = text.splitlines(keepends=True)
        if not raw_lines:
            raise ValueError("CSV is missing a header row.")
        header_idx, _hdrs, resolved_fmt = _detect_header_and_format(
            [ln.rstrip("\r\n") for ln in raw_lines], fmt
        )
        # Prefer Payee/Merchant/Vendor BEFORE Description on non-Mercury exports (preserves Relay/Chase vendors).
        if resolved_fmt == "mercury":
            counterparty_aliases = ("description", "counterparty", "vendor", "name")
        else:
            counterparty_aliases = (
                "payee",
                "merchant",
                "vendor",
                "counterparty",
                "name",
                "customer description",
                "description",
                "details",
            )
        effective_invert = True if (resolved_fmt == "amex" and invert_sign is None) else bool(invert_sign)

        # Slice original text at byte/char offset to preserve embedded CRLF/quotes intact.
        char_offset = sum(len(ln) for ln in raw_lines[:header_idx])
        csv_body = text[char_offset:]
        reader = csv.DictReader(io.StringIO(csv_body))
        fieldnames = reader.fieldnames
        if not fieldnames:
            raise ValueError("CSV is missing a header row.")
        norm_map = {re.sub(r"\s+", " ", (h or "").strip().lower()): h for h in fieldnames}
        has_single_amt = any(k in norm_map for k in amount_aliases)
        has_split_amt = any(k in norm_map for k in debit_aliases) or any(k in norm_map for k in credit_aliases)
        if not has_single_amt and not has_split_amt:
            raise ValueError("CSV must contain an 'Amount' column or Debit/Credit columns.")
        if not any(k in norm_map for k in date_aliases):
            raise ValueError("CSV must contain a recognized date column (e.g., 'Date (UTC)', 'Posting Date', or 'Date').")

        def _pick(row: dict[str, str], candidates: tuple[str, ...]) -> str:
            for cand in candidates:
                orig_key = norm_map.get(cand)
                if orig_key is not None and row.get(orig_key) is not None:
                    val = str(row.get(orig_key) or "").strip()
                    if val:
                        return val
            return ""

        def _pick_first_present(row: dict[str, str], candidates: tuple[str, ...]) -> str:
            """Legacy first-present lookup (preserves Mercury CSV dedupe hashes when Bank Description is blank)."""
            for cand in candidates:
                orig_key = norm_map.get(cand)
                if orig_key is not None and row.get(orig_key) is not None:
                    return str(row.get(orig_key) or "").strip()
            return ""

        raw_rows: list[dict[str, str]] = []
        for row_idx, row in enumerate(reader, start=1):
            if row_idx > 25_000:
                raise ValueError("CSV exceeds 25,000-row safety limit.")
            raw_rows.append(row)

        # Detect unsigned single-amount exports paired with a Debit/Credit direction column.
        parsed_single_amounts: list[int | None] = []
        all_positive = True
        if has_single_amt:
            for row in raw_rows:
                amt_raw = _pick(row, amount_aliases)
                if not amt_raw:
                    parsed_single_amounts.append(None)
                    continue
                val = amount_to_cents(amt_raw)
                parsed_single_amounts.append(val)
                if val < 0:
                    all_positive = False

        out: list[dict[str, Any]] = []
        seen_counts: dict[str, int] = {}
        debit_tokens = {"debit", "dr", "withdrawal", "outflow"}
        credit_tokens = {"credit", "cr", "deposit", "inflow"}
        for row_idx, row in enumerate(raw_rows, start=1):
            if has_single_amt:
                val = parsed_single_amounts[row_idx - 1]
                if val is None:
                    continue
                cents = val
                if not effective_invert and all_positive and cents > 0:
                    # Scan ALL direction columns for the first recognized debit/credit token.
                    for d_cand in direction_aliases:
                        orig_key = norm_map.get(d_cand)
                        if orig_key is None or row.get(orig_key) is None:
                            continue
                        tok = str(row.get(orig_key) or "").strip().lower()
                        if tok in debit_tokens:
                            cents = -cents
                            break
                        if tok in credit_tokens:
                            break
            else:
                debit_raw = _pick(row, debit_aliases)
                credit_raw = _pick(row, credit_aliases)
                if not debit_raw and not credit_raw:
                    continue
                debit_c = abs(amount_to_cents(debit_raw)) if debit_raw else 0
                credit_c = abs(amount_to_cents(credit_raw)) if credit_raw else 0
                cents = credit_c - debit_c
            if effective_invert:
                cents = -cents

            date_raw = _pick(row, date_aliases)
            posted_at = _normalize_date(date_raw)
            if not posted_at:
                raise ValueError(f"Row {row_idx}: unrecognized date {date_raw!r}. Use YYYY-MM-DD, MM-DD-YYYY, or MM/DD/YYYY.")

            # Pick counterparty and preserve unused 'description' column in memo.
            cp_raw = ""
            cp_used_key = ""
            for cand in counterparty_aliases:
                orig_key = norm_map.get(cand)
                if orig_key is not None and row.get(orig_key) is not None:
                    v = str(row.get(orig_key) or "").strip()
                    if v:
                        cp_raw = v
                        cp_used_key = cand
                        break
            counterparty = scrub_surrogates(cp_raw or "Unknown")[:160]
            memo_raw = _pick(row, memo_aliases)
            if resolved_fmt != "mercury" and cp_used_key != "description":
                extra_desc = _pick(row, ("description",))
                if extra_desc and extra_desc != cp_raw:
                    memo_raw = f"{extra_desc} | {memo_raw}" if memo_raw else extra_desc
            bank_desc = scrub_surrogates(memo_raw)[:400]

            is_chase_card = (
                resolved_fmt == "chase"
                and "transaction date" in norm_map
                and "post date" in norm_map
                and "details" not in norm_map
            )
            if is_chase_card or resolved_fmt == "amex":
                kind = "card"
            else:
                kind_raw = _pick(row, method_aliases) or "other"
                kind = _SAFE_METHOD_RE.sub("", kind_raw).lower()[:40] or "other"
            status = scrub_surrogates(_pick(row, ("status",)) or "posted").lower()[:30]
            source_acct = scrub_surrogates(_pick(row, ("source account", "account")))[:80]
            acct = source_acct or scrub_surrogates(account_label)[:80]
            explicit_id = _pick(row, id_aliases)
            if explicit_id:
                clean_id = scrub_surrogates(explicit_id)
                if resolved_fmt == "mercury":
                    # Preserve exact Mercury ID behavior so duplicate exports collapse cleanly.
                    tx_id = clean_id[:100]
                else:
                    acct_slug = re.sub(r"[^a-z0-9]+", "_", acct.lower()).strip("_")[:24] or "acct"
                    base_id = f"{resolved_fmt}_{acct_slug}_{clean_id}"[:90]
                    content_sig = hashlib.sha256(
                        f"{posted_at}|{cents}|{counterparty.lower()}|{bank_desc.lower()}".encode("utf-8")
                    ).hexdigest()[:8]
                    tx_id = f"{base_id}_{content_sig}"[:100]
            else:
                # Use legacy first-present lookup for Mercury Bank Description so blank Bank Description
                # with/without Note keeps the exact historical csv_ ID (zero duplicate re-imports).
                if resolved_fmt == "mercury":
                    legacy_desc = scrub_surrogates(_pick_first_present(row, memo_aliases))[:400]
                    sig = f"{source_acct.lower()}|{posted_at}|{cents}|{counterparty.lower()}|{legacy_desc.lower()}"
                else:
                    sig = f"{resolved_fmt}|{acct.lower()}|{posted_at}|{cents}|{counterparty.lower()}|{bank_desc.lower()}"
                occ = seen_counts.get(sig, 0) + 1
                seen_counts[sig] = occ
                tx_id = "csv_" + hashlib.sha256(f"{sig}|{occ}".encode("utf-8")).hexdigest()[:24]

            out.append(
                {
                    "mercury_id": tx_id,
                    "account_mercury_id": acct,
                    "posted_at": posted_at,
                    "amount_cents": cents,
                    "counterparty": counterparty,
                    "description": bank_desc,
                    "payment_method": kind,
                    "status": status,
                    "source": "csv_import" if resolved_fmt == "mercury" else f"csv_{resolved_fmt}",
                }
            )
    except csv.Error as exc:
        raise ValueError(f"Malformed CSV file: {exc}") from exc
    return out


def parse_mercury_csv(raw_bytes: bytes, *, account_label: str = "Mercury CSV Import") -> list[dict[str, Any]]:
    """Parse standard Mercury CSV exports (delegates to parse_bank_csv with bank_format='mercury')."""
    return parse_bank_csv(raw_bytes, account_label=account_label, bank_format="mercury")
