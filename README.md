# PennLedger

**Local-first small-business bookkeeping, cash flow & CPA-prep organizer.**

Built by **Pennview Labs** on top of public MIT-licensed [`rivendale/localscribe`](https://github.com/rivendale/localscribe).

> **Important Notice:** PennLedger is an open-source, MIT-licensed local bookkeeping organization and CPA-preparation utility provided AS-IS. It is **not** a hosted SaaS product, **not** a licensed CPA, tax preparer, or legal/financial advisor. Confirm all Schedule C categorizations, deductions, 1099-NEC filings, and quarterly estimated tax payments with a qualified CPA before filing.

![PennLedger local web UI showing overview cards, Monthly Profit & Loss, and read-only Mercury sync](docs/pennledger-ui.png)

## Core Features
- **Generic Multi-Bank CSV Importer + Strictly Read-Only Mercury API v1 Client:**
  - Drag-drop CSV exports from **Mercury, Chase, Relay, Amex, Bank of America, Stripe, or any bank** (supports single `Amount` or split `Debit`/`Credit` columns, unsigned amounts paired with a Debit/Credit direction column, and automatic sign inversion for detected Amex CSVs). *Note: Stripe CSVs import gross `Amount` (enter processing fees separately).*
  - Optional Mercury API v1 client hard-blocked to `GET` requests against `https://api.mercury.com/api/v1` and `https://api-sandbox.mercury.com/api/v1` with `trust_env=False`, `follow_redirects=False`, bounded pagination, and automatic token redaction.
- **Exact Integer-Cent Ledger (SQLite WAL + `secure_delete`):** Every transaction uses signed integer `amount_cents` (zero floating-point drift), idempotent upserts, IRS Schedule C categories, and vendor auto-tag rules.
- **Local Receipt OCR & Matching (`localscribe`):** Upload receipt PDFs/images, transcribe locally via Ollama/LM Studio/`llama-server` or offline Tesseract fallback, extract probable amount/date/vendor, and auto-match against bank transactions.
- **Deterministic Tax, Runway & 1099-NEC Engine (`Decimal`):**
  - Monthly & YTD P&L by Schedule C line (excluding transfers, owner draws, and owner contributions; automatic 50% meals deductible note).
  - Cash Flow & Runway calculator.
  - Quarterly Estimated Tax estimator (SE tax + configurable federal rate + **configurable state income tax rate** `0%–15%`, presets for PA `3.07%`, no-income-tax states `0%`, IL `4.95%`, CO `4.40%`, or custom).
  - **1099-NEC Watchlist** using year-aware federal thresholds (`>= $2,000` for 2026+, `>= $600` for 2025 and earlier; excludes credit/debit card payments covered by 1099-K). Confirm state 1099-NEC rules with your CPA.
- **Safe CPA-Prep Exports:** Formula-injection-neutralized CSV plus printable Schedule C Markdown and PDF exports.
- **Privacy & Security by Default:** Data stored outside the repo at `~/pennledger-data` (`%USERPROFILE%\pennledger-data` on Windows; override via `PENNLEDGER_DATA_DIR`), created with `0700` owner-only permissions on macOS/Linux; on Windows, the default location relies on user-profile ACLs (custom paths inherit that folder's ACLs). Loopback-only UI (`127.0.0.1:8770`), IPv6-safe Host allowlist, exact `Origin` + `Sec-Fetch-Site` CSRF guard, strict CSP, `Cache-Control: no-store`, and DOM-only rendering.

## 60-Second Quick Start

**Prerequisites:** Python 3.11+, Git (for the pinned `localscribe` dependency), and optional Tesseract OCR for offline receipt scanning.

- **Windows (double-click):** `scripts\launch-windows.bat`
- **macOS (double-click):** `scripts/launch-macos.command`
  - *If downloaded as a ZIP:* run `chmod +x scripts/launch-macos.command` once in Terminal.
  - *If Gatekeeper blocks first launch (macOS 15+):* open **System Settings → Privacy & Security → Open Anyway**.
- **Linux / WSL2:**
  ```bash
  python3 -m venv .venv && . .venv/bin/activate
  pip install -e .
  bash scripts/run-local.sh
  # Opens http://127.0.0.1:8770 (data at ~/pennledger-data)
  ```

> **Upgrading from an earlier version?** The default data folder moved to `~/pennledger-data` and existing data is not moved automatically. With PennLedger stopped, move your old data folder or set `PENNLEDGER_DATA_DIR=/path/to/your-data`.

### Mercury Read-Only API Token Setup (Optional)

1. In Mercury Dashboard → **Settings → Tokens**, create a **Read-Only** API token (never grant send/write permissions).
2. Store it outside any repository with owner-only permissions:

```bash
mkdir -p ~/.config/pennledger && chmod 700 ~/.config/pennledger
umask 077 && printf '%s' 'secret-token:mercury_production_...' > ~/.config/pennledger/mercury-ro.token
chmod 600 ~/.config/pennledger/mercury-ro.token
export MERCURY_API_TOKEN_FILE="$HOME/.config/pennledger/mercury-ro.token"
bash scripts/run-local.sh
```

Or skip the API token entirely and drag-drop any bank CSV export directly into **Transactions & Rules**.

## Testing

```bash
PYTHONPATH=src pytest -v
```

## Contributing & Security

- [Contributing Guide](CONTRIBUTING.md)
- [Security Policy](SECURITY.md)
- [MIT License](LICENSE)
