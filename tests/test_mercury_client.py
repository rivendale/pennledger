"""Synthetic tests for GET-only MercuryClient and offline Mercury CSV parser."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from pennledger.mercury_client import (
    MercuryClient,
    MercuryReadOnlyError,
    amount_to_cents,
    format_cents,
    parse_mercury_csv,
)


def test_amount_to_cents_and_format() -> None:
    assert amount_to_cents("1,234.56") == 123456
    assert amount_to_cents("-$19.99") == -1999
    assert amount_to_cents("(42.50)") == -4250
    assert amount_to_cents("0.10") + amount_to_cents("0.20") == 30
    assert format_cents(-12345) == "-$123.45"
    with pytest.raises(ValueError):
        amount_to_cents("NaN")
    with pytest.raises(ValueError):
        amount_to_cents(True)


def test_mercury_client_get_only_no_redirects_and_redacts_token() -> None:
    tok = "secret-token:mercury_sandbox_synthetic999"
    client = MercuryClient(tok, base_url="https://api-sandbox.mercury.com/api/v1")
    with pytest.raises(MercuryReadOnlyError, match="strictly read-only"):
        client._request("POST", "/transactions")
    with pytest.raises(MercuryReadOnlyError, match="strictly read-only"):
        client._request("DELETE", "/accounts")

    captured = {}

    class DummyResp:
        def __init__(self, status_code: int, payload=None, text: str = ""):
            self.status_code = status_code
            self._payload = payload
            self.text = text

        def json(self):
            return self._payload

    class DummyClient:
        def __init__(self, **kw):
            captured.update(kw)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def request(self, method, url, headers=None, params=None):
            assert method == "GET"
            if url.endswith("/accounts"):
                return DummyResp(200, {"accounts": [{"id": "acct_1", "name": "Ops Checking", "currentBalance": 12500.50, "availableBalance": 12000.00}]})
            return DummyResp(401, text=f"Bad auth {tok}")

    with patch("pennledger.mercury_client.httpx.Client", DummyClient):
        accts = client.list_accounts()
        assert captured["trust_env"] is False
        assert captured["follow_redirects"] is False
        assert accts[0]["current_balance_cents"] == 1250050
        with pytest.raises(MercuryReadOnlyError) as exc_info:
            client.list_transactions()
        assert "synthetic999" not in str(exc_info.value)


def test_parse_mercury_csv_handles_duplicates_dates_and_preserves_failed() -> None:
    csv_bytes = (
        "Date (UTC),Description,Amount,Status,Source Account,Bank Description,Payment Method\n"
        "07-22-2026,Coffee Shop,-12.50,Sent,Checking,COFFEE,Card\n"
        "07-22-2026,Coffee Shop,-12.50,Sent,Checking,COFFEE,Card\n"
        "2026-03-02,Failed Wire,-500.00,Failed,Checking,WIRE,Domestic Wire\n"
        "2026-03-05,Client Payment,4500.00,Sent,Checking,INV 101,ACH\n"
    ).encode("utf-8")
    rows = parse_mercury_csv(csv_bytes, account_label="Label A")
    assert len(rows) == 4  # Failed rows preserved faithfully; excluded in analytics layer
    assert rows[0]["posted_at"] == "2026-07-22"
    assert rows[0]["mercury_id"] != rows[1]["mercury_id"]  # Occurrence-aware dedupe ID
    assert rows[2]["status"] == "failed"
    assert rows[3]["amount_cents"] == 450000

    # Re-importing a CSV WITHOUT a Source Account column under different account_label yields identical IDs (S3)
    no_acct_csv = (
        "Date (UTC),Description,Amount,Status,Bank Description,Payment Method\n"
        "07-22-2026,Coffee Shop,-12.50,Sent,COFFEE,Card\n"
    ).encode("utf-8")
    na_a = parse_mercury_csv(no_acct_csv, account_label="Label A")
    na_b = parse_mercury_csv(no_acct_csv, account_label="Label B")
    assert na_a[0]["mercury_id"] == na_b[0]["mercury_id"]

    # Different Source Account values keep distinct IDs (S2)
    diff_acct = (
        "Date (UTC),Description,Amount,Status,Source Account\n"
        "07-22-2026,Wire Fee,-15.00,Sent,Checking A\n"
        "07-22-2026,Wire Fee,-15.00,Sent,Checking B\n"
    ).encode("utf-8")
    da = parse_mercury_csv(diff_acct)
    assert da[0]["mercury_id"] != da[1]["mercury_id"]

    # Invalid calendar date rejected instead of silently vanishing from yearly reports
    bad_date = (
        "Date (UTC),Description,Amount,Status\n"
        "99-99-2026,Bad Vendor,-10.00,Sent\n"
    ).encode("utf-8")
    with pytest.raises(ValueError, match="unrecognized date"):
        parse_mercury_csv(bad_date)
