# Security Policy

PennLedger is a **100% local, single-user** bookkeeping and CPA-preparation utility for small business owners.

## Privacy & Threat Model
- **Zero cloud custody:** PennLedger stores all ledgers, receipt scans, and exports strictly on your machine (`~/pennledger-data` on macOS/Linux with mode `0700`; `%USERPROFILE%\pennledger-data` on Windows protected by user-profile ACLs).
- **Strictly read-only Mercury API v1 client:** Hard-blocked to `GET` requests against `https://api.mercury.com/api/v1` and `https://api-sandbox.mercury.com/api/v1` with `trust_env=False`, `follow_redirects=False`, and automatic token redaction.
- **Token file hardening:** `MERCURY_API_TOKEN_FILE` enforces `O_NOFOLLOW`, `O_NONBLOCK`, regular-file check, current-user ownership, and `chmod 600`.
- **Loopback-only binding:** Launchers bind strictly to `127.0.0.1` (`validate_bind_host` allows only `127.0.0.1`, `::1`, `localhost`). Host allowlist, exact scheme/host/port `Origin` + `Sec-Fetch-Site` CSRF validation, strict CSP, `Cache-Control: no-store`, and DOM-only rendering protect incoming HTTP requests.
- **Formula-safe exports:** CSV exports neutralize spreadsheet formula injection across Unicode whitespace while preserving numeric negative USD amounts.

## Reporting a Vulnerability
Please open a private GitHub Security Advisory on `rivendale/pennledger` (or contact maintainers privately if advisories are not yet enabled). Never attach real bank exports, tax returns, or API tokens to issues.
