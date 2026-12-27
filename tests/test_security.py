"""Security boundary tests for PennLedger (Mercury URL allowlist, token file perms, redaction, data dir)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from pennledger.security import (
    LocalOnlyViolationError,
    ensure_data_dir,
    load_mercury_token,
    redact_secrets,
    safe_vault_path,
    validate_bind_host,
    validate_mercury_base_url,
)


def test_mercury_base_url_allowlist() -> None:
    assert validate_mercury_base_url("https://api.mercury.com/api/v1") == "https://api.mercury.com/api/v1"
    assert validate_mercury_base_url("https://api-sandbox.mercury.com/api/v1/") == "https://api-sandbox.mercury.com/api/v1"
    for bad in (
        "http://api.mercury.com/api/v1",
        "https://evil.example.com/api/v1",
        "https://user:pass@api.mercury.com/api/v1",
        "https://api.mercury.com/api/v1?x=1",
        "https://api.mercury.com:8443/api/v1",
        "https://api.mercury.com/api/v2",
    ):
        with pytest.raises(LocalOnlyViolationError):
            validate_mercury_base_url(bad)


def test_token_file_permissions_symlink_and_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tok_file = tmp_path / "mercury.token"
    tok_file.write_text("secret-token:mercury_production_fake123456\n", encoding="utf-8")
    os.chmod(tok_file, 0o644)
    monkeypatch.setenv("MERCURY_API_TOKEN_FILE", str(tok_file))
    with pytest.raises(LocalOnlyViolationError, match="chmod 600"):
        load_mercury_token()

    os.chmod(tok_file, 0o600)
    assert load_mercury_token() == "secret-token:mercury_production_fake123456"

    link = tmp_path / "link.token"
    link.symlink_to(tok_file)
    monkeypatch.setenv("MERCURY_API_TOKEN_FILE", str(link))
    with pytest.raises(LocalOnlyViolationError, match="symlink"):
        load_mercury_token()

    # Whitespace/control chars inside token rejected
    bad_tok = tmp_path / "bad.token"
    bad_tok.write_text("secret-token:abc\ndef", encoding="utf-8")
    os.chmod(bad_tok, 0o600)
    monkeypatch.setenv("MERCURY_API_TOKEN_FILE", str(bad_tok))
    with pytest.raises(LocalOnlyViolationError, match="whitespace or control"):
        load_mercury_token()

    redacted = redact_secrets(
        "Error Authorization: Bearer secret-token:mercury_production_fake123456 leaked",
        "secret-token:mercury_production_fake123456",
    )
    assert "fake123456" not in redacted
    assert "[REDACTED" in redacted


def test_data_dir_and_bind_host_guards(tmp_path: Path) -> None:
    root = ensure_data_dir(tmp_path / "books")
    assert (root / "receipts").is_dir() and (root / "db").is_dir() and (root / "exports").is_dir()
    if os.name == "posix":
        assert (root.stat().st_mode & 0o777) == 0o700
    with pytest.raises(LocalOnlyViolationError):
        safe_vault_path(root, "../escape", subdir="receipts")
    assert validate_bind_host("127.0.0.1") == "127.0.0.1"
    with pytest.raises(LocalOnlyViolationError):
        validate_bind_host("0.0.0.0")
