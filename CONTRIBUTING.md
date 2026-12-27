# Contributing to PennLedger

Thanks for contributing! PennLedger stays intentionally local-first, read-only toward banks, and easy for small-business owners and CPAs to audit.

1. **Zero real financial data:** Never commit real bank statements, tax returns, EINs, API tokens, or data directories (`~/pennledger-data`). Use fictional CSVs and screenshots only.
2. **Exact money math:** Store amounts as signed integer cents (`amount_cents`) and compute tax/1099 totals with `Decimal` — never floating-point arithmetic.
3. **Read-only Mercury guarantee:** Keep Mercury API calls strictly `GET` against `api.mercury.com` / `api-sandbox.mercury.com` with `trust_env=False`, `follow_redirects=False`, and hardened token-file checks.
4. **Strict local-only security:** Keep loopback-only binding, exact `Origin` + `Sec-Fetch-Site` CSRF validation, strict CSP, formula-safe CSV exports, and DOM-only frontend rendering (zero `innerHTML` sinks).
5. **Run before opening a PR:**
   ```bash
   PYTHONPATH=src pytest -v
   ```
