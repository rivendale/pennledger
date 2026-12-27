"""Security, data-directory containment, Mercury URL allowlist, and token-redaction guards."""

from __future__ import annotations

import errno
import os
import re
import stat
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from localscribe.security import (
    ALLOWED_LOOPBACK_HOSTS,
    DEFAULT_LLM_URL,
    LocalOnlyViolationError,
    ensure_vault as _ensure_vault,
    is_loopback_endpoint,
    resolve_vault_dir as _resolve_vault_dir,
    safe_vault_path,
    validate_bind_host,
    validate_local_endpoint,
)

DEFAULT_DATA_DIR = Path.home() / "pennledger-data"
DATA_ENV_VAR = "PENNLEDGER_DATA_DIR"
DEFAULT_MERCURY_BASE_URL = "https://api.mercury.com/api/v1"
ALLOWED_MERCURY_HOSTS = frozenset({"api.mercury.com", "api-sandbox.mercury.com"})
_TOKEN_RE = re.compile(r"secret-token:[^\s\"'<>]+")
_BEARER_RE = re.compile(r"(Authorization:\s*Bearer\s+)[^\s\"'<>]+", re.IGNORECASE)


def resolve_data_dir(data_root: Path | None = None) -> Path:
    """Resolve the PennLedger data directory (default ~/pennledger-data)."""
    return _resolve_vault_dir(data_root, env_var=DATA_ENV_VAR, default_dir=DEFAULT_DATA_DIR)


def ensure_data_dir(data_root: Path | None = None) -> Path:
    """Create the owner-only (0700) PennLedger data tree (receipts, exports, db)."""
    return _ensure_vault(
        data_root,
        subdirs=("receipts", "exports", "db"),
        env_var=DATA_ENV_VAR,
        default_dir=DEFAULT_DATA_DIR,
    )


def validate_token_value(token: str) -> str:
    """Ensure an API token is non-empty and contains no whitespace or control characters."""
    clean = (token or "").strip()
    if not clean:
        raise LocalOnlyViolationError("Mercury read-only API token cannot be empty.")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise LocalOnlyViolationError("Mercury API token contains invalid whitespace or control characters.")
    return clean


def validate_mercury_base_url(url: str | None = None) -> str:
    """Allow strictly HTTPS Mercury production or sandbox API v1 endpoints."""
    raw = (url or DEFAULT_MERCURY_BASE_URL).strip()
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise LocalOnlyViolationError(f"Malformed Mercury API URL: {exc}") from exc
    if parsed.scheme != "https":
        raise LocalOnlyViolationError("Mercury API endpoint must use https://.")
    if parsed.username is not None or parsed.password is not None:
        raise LocalOnlyViolationError("Credentials in Mercury API URL are forbidden.")
    if parsed.query or parsed.fragment:
        raise LocalOnlyViolationError("Query strings and fragments are forbidden in Mercury base URL.")
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in ALLOWED_MERCURY_HOSTS:
        raise LocalOnlyViolationError(
            f"Refusing non-Mercury host {host!r}. Allowed: {', '.join(sorted(ALLOWED_MERCURY_HOSTS))}."
        )
    if port is not None and port != 443:
        raise LocalOnlyViolationError("Mercury API endpoint must use standard HTTPS port 443.")
    clean_path = parsed.path.rstrip("/") or "/api/v1"
    if clean_path != "/api/v1":
        raise LocalOnlyViolationError(f"Mercury base path must be '/api/v1', got {clean_path!r}.")
    return urlunsplit(("https", host, clean_path, "", ""))


def load_mercury_token() -> str | None:
    """Load a read-only Mercury API token via O_NOFOLLOW + fstat owner/0600 check or MERCURY_API_TOKEN."""
    file_env = (os.environ.get("MERCURY_API_TOKEN_FILE") or "").strip()
    if file_env:
        tok_path = Path(file_env).expanduser()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(tok_path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP or tok_path.is_symlink():
                raise LocalOnlyViolationError(f"Refusing symlinked Mercury token file: {tok_path}") from exc
            raise LocalOnlyViolationError(f"Cannot open Mercury token file {tok_path}: {exc}") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise LocalOnlyViolationError(f"Mercury token path is not a regular file: {tok_path}")
            if os.name == "posix":
                if st.st_uid != os.getuid():
                    raise LocalOnlyViolationError(f"Mercury token file {tok_path} is not owned by the current user.")
                if st.st_mode & 0o077:
                    raise LocalOnlyViolationError(
                        f"Mercury token file {tok_path} has permissive mode {oct(st.st_mode & 0o777)}; run chmod 600."
                    )
            try:
                with os.fdopen(fd, "r", encoding="utf-8") as fh:
                    fd = -1
                    raw = fh.read()
            except UnicodeDecodeError as exc:
                raise LocalOnlyViolationError(f"Mercury token file {tok_path} is not valid UTF-8.") from exc
        finally:
            if fd >= 0:
                os.close(fd)
        return validate_token_value(raw)

    direct = (os.environ.get("MERCURY_API_TOKEN") or "").strip()
    return validate_token_value(direct) if direct else None


def redact_secrets(text: str, token: str | None = None) -> str:
    """Scrub API tokens and Authorization headers from errors, notes, and logs (before any slicing)."""
    out = str(text or "")
    if token:
        out = out.replace(token, "[REDACTED_TOKEN]")
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    return out


__all__ = [
    "ALLOWED_LOOPBACK_HOSTS",
    "ALLOWED_MERCURY_HOSTS",
    "DATA_ENV_VAR",
    "DEFAULT_DATA_DIR",
    "DEFAULT_LLM_URL",
    "DEFAULT_MERCURY_BASE_URL",
    "LocalOnlyViolationError",
    "ensure_data_dir",
    "is_loopback_endpoint",
    "load_mercury_token",
    "redact_secrets",
    "resolve_data_dir",
    "safe_vault_path",
    "validate_bind_host",
    "validate_local_endpoint",
    "validate_mercury_base_url",
    "validate_token_value",
]
