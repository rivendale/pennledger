"""FastAPI application for PennLedger (loopback-only, IPv6-safe Host/Origin guards, strict CSP)."""

from __future__ import annotations

import os
import re
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from localscribe.llm_client import LocalLlmClient, ocr_tesseract_fallback, scrub_surrogates, tesseract_available
from localscribe.pdf_engine import MAX_UPLOAD_BYTES, ingest_document
from pennledger.analytics import (
    compute_1099_nec_watch,
    compute_cash_runway,
    compute_pnl,
    estimate_quarterly_taxes,
    rank_receipt_matches,
    threshold_1099_cents,
)
from pennledger.demo import DemoSeedConflictError, seed_demo_business
from pennledger.exports import build_cpa_markdown, build_cpa_pdf, export_transactions_csv
from pennledger.ledger import LedgerStore
from pennledger.mercury_client import MercuryClient, MercuryReadOnlyError, parse_bank_csv
from pennledger.security import (
    DEFAULT_LLM_URL,
    DEFAULT_MERCURY_BASE_URL,
    LocalOnlyViolationError,
    is_loopback_endpoint,
    load_mercury_token,
    redact_secrets,
    safe_vault_path,
    validate_local_endpoint,
    validate_mercury_base_url,
)

STATIC_DIR = Path(__file__).parent / "static"
_ID_RE = re.compile(r"^[a-f0-9]{16}$")
_MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 2 * 1024 * 1024
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_HOST_IPV6_RE = re.compile(r"^\[([0-9a-f:]+)\](?::([0-9]{1,5}))?$")
_HOST_PLAIN_RE = re.compile(r"^([a-z0-9.-]+?)\.?(?::([0-9]{1,5}))?$")

STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def _extract_host(raw_host: str) -> str:
    h = (raw_host or "").strip().lower()
    if not h:
        return ""
    m = _HOST_IPV6_RE.fullmatch(h) if h.startswith("[") else _HOST_PLAIN_RE.fullmatch(h)
    if not m:
        return ""
    host, port = m.group(1), m.group(2)
    if port is not None and not (1 <= int(port) <= 65535):
        return ""
    return host


def _expected_origin(request) -> str:
    scheme = (request.scope.get("scheme") or "http").lower()
    host = (request.headers.get("host") or "").strip().lower()
    return f"{scheme}://{host}"


def _apply_security_headers(resp, path: str) -> None:
    resp.headers["Content-Security-Policy"] = STRICT_CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"


def _check_id(value: str) -> str:
    if not _ID_RE.fullmatch(value or ""):
        raise HTTPException(status_code=400, detail="Invalid identifier format.")
    return value


def _cleanup_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _read_bounded_upload(file_obj, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = file_obj.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail="Upload exceeds safety limit.")
        chunks.append(chunk)
    return b"".join(chunks)


class MercurySyncRequest(BaseModel):
    base_url: str = DEFAULT_MERCURY_BASE_URL
    start: str | None = Field(default=None, max_length=10)
    end: str | None = Field(default=None, max_length=10)


class TransactionPatch(BaseModel):
    category: str = Field(max_length=80)
    contractor_1099_eligible: bool | None = None
    notes: str | None = Field(default=None, max_length=500)


class RuleCreate(BaseModel):
    pattern: str = Field(min_length=2, max_length=120)
    category: str = Field(max_length=80)
    contractor_1099_eligible: bool = False
    apply_existing: bool = True


class ReceiptMatchRequest(BaseModel):
    transaction_id: str | None = Field(default=None, max_length=32)


def create_app(
    data_dir: Path | None = None,
    llm_url: str | None = None,
    vision_model: str | None = None,
) -> FastAPI:
    store = LedgerStore(data_dir)
    initial_llm = validate_local_endpoint(llm_url or os.environ.get("PENNLEDGER_LLM_URL", DEFAULT_LLM_URL))
    runtime_cfg = {
        "llm_url": initial_llm,
        "vision_model": (vision_model or os.environ.get("PENNLEDGER_VISION_MODEL", "qwen2.5vl:7b")).strip(),
    }
    upload_sem = threading.Semaphore(2)

    def _run_receipt_ocr(image_path: Path, engine_mode: str) -> tuple[str, str, str]:
        fallback_note = ""
        if engine_mode == "tesseract":
            res = ocr_tesseract_fallback(image_path)
            return res.text, res.engine, res.notes
        client = LocalLlmClient(base_url=runtime_cfg["llm_url"], vision_model=runtime_cfg["vision_model"])
        probe = client.probe()
        if probe.get("available"):
            try:
                res = client.transcribe_image(image_path)
                if res.ok or engine_mode == "vlm":
                    return res.text, res.engine, res.notes
                fallback_note = f"Vision LLM returned unusable output ({res.notes}); fell back to Tesseract. "
            except Exception as exc:
                if engine_mode == "vlm":
                    raise HTTPException(
                        status_code=502,
                        detail=f"Local vision LLM failed: {scrub_surrogates(str(exc))[:180]}",
                    ) from exc
                fallback_note = f"Vision LLM failed ({scrub_surrogates(str(exc))[:120]}); fell back to Tesseract. "
        elif engine_mode == "vlm":
            raise HTTPException(status_code=503, detail=f"Local vision LLM unreachable at {runtime_cfg['llm_url']}.")
        res = ocr_tesseract_fallback(image_path)
        return res.text, res.engine, (fallback_note + (res.notes or "")).strip()

    app = FastAPI(title="PennLedger", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_and_csrf_middleware(request, call_next):
        req_path = request.scope.get("path", "")
        if _extract_host(request.headers.get("host") or "") not in _ALLOWED_HOSTS:
            resp = JSONResponse(status_code=400, content={"detail": "Invalid host header."})
            _apply_security_headers(resp, req_path)
            return resp
        if request.method in _STATE_CHANGING_METHODS:
            if (request.headers.get("sec-fetch-site") or "").strip().lower() == "cross-site":
                resp = JSONResponse(status_code=403, content={"detail": "Cross-site state-changing requests are blocked."})
                _apply_security_headers(resp, req_path)
                return resp
            origin = (request.headers.get("origin") or "").strip()
            if origin:
                try:
                    parsed_o = urlsplit(origin)
                except ValueError:
                    resp = JSONResponse(status_code=403, content={"detail": "Malformed Origin header."})
                    _apply_security_headers(resp, req_path)
                    return resp
                o_norm = f"{parsed_o.scheme.lower()}://{parsed_o.netloc.lower()}" if parsed_o.scheme and parsed_o.netloc else ""
                if not o_norm or o_norm != _expected_origin(request):
                    resp = JSONResponse(status_code=403, content={"detail": "Cross-origin requests are blocked."})
                    _apply_security_headers(resp, req_path)
                    return resp
            if req_path in {"/api/receipts", "/api/import/csv"}:
                cl_raw = request.headers.get("content-length")
                if cl_raw is not None:
                    try:
                        if int(cl_raw) > _MAX_REQUEST_BYTES:
                            resp = JSONResponse(status_code=413, content={"detail": "Upload exceeds safety limit."})
                            _apply_security_headers(resp, req_path)
                            return resp
                    except ValueError:
                        resp = JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header."})
                        _apply_security_headers(resp, req_path)
                        return resp
        resp = await call_next(request)
        _apply_security_headers(resp, req_path)
        return resp

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        token_configured = False
        token_error = None
        try:
            token_configured = load_mercury_token() is not None
        except LocalOnlyViolationError as exc:
            token_error = str(exc)
        return {
            "ok": True,
            "data_dir": str(store.data_dir),
            "mercury_token_configured": token_configured,
            "mercury_token_error": token_error,
            "tesseract_available": tesseract_available(),
            "llm_url": runtime_cfg["llm_url"],
            "llm_is_loopback": is_loopback_endpoint(runtime_cfg["llm_url"]),
            "default_year": datetime.now(timezone.utc).year,
        }

    @app.get("/api/categories")
    def list_categories() -> dict[str, Any]:
        return {"categories": store.list_categories()}

    @app.get("/api/overview")
    def overview(
        year: int | None = Query(default=None, ge=2000, le=2100),
        federal_rate: str = Query(default="0.22", max_length=12),
        state_rate: str = Query(default="0.0307", max_length=12),
        state_label: str = Query(default="", max_length=32),
    ) -> dict[str, Any]:
        txs = store.list_transactions(year=year)
        accounts = store.list_accounts()
        pnl = compute_pnl(txs, year=year)
        runway = compute_cash_runway(accounts, pnl["monthly"])
        try:
            tax = estimate_quarterly_taxes(
                pnl["net_profit_cents"],
                federal_effective_rate=federal_rate,
                state_tax_rate=state_rate,
                state_label=state_label,
                year=year,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        watch_1099 = compute_1099_nec_watch(txs, year=year)
        return {
            "year": year,
            "accounts": accounts,
            "pnl": pnl,
            "runway": runway,
            "tax": tax,
            "watch_1099": watch_1099,
            "threshold_1099_cents": threshold_1099_cents(year),
        }

    @app.post("/api/demo/seed")
    def demo_seed() -> dict[str, Any]:
        try:
            return seed_demo_business(store)
        except DemoSeedConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/mercury/sync")
    def sync_mercury(body: MercurySyncRequest) -> dict[str, Any]:
        token = None
        try:
            token = load_mercury_token()
            if not token:
                raise HTTPException(
                    status_code=400,
                    detail="No Mercury read-only token configured. Set MERCURY_API_TOKEN_FILE (chmod 600) or import CSV.",
                )
            safe_url = validate_mercury_base_url(body.base_url)
            client = MercuryClient(token, base_url=safe_url)
            accounts = client.list_accounts()
            txs = client.list_transactions(start=body.start, end=body.end)
            counts = store.sync_mercury_batch(accounts, txs)
            return {**counts, "truncated": bool(client.last_sync_truncated)}
        except LocalOnlyViolationError as exc:
            raise HTTPException(status_code=400, detail=redact_secrets(str(exc), token)) from exc
        except MercuryReadOnlyError as exc:
            raise HTTPException(status_code=502, detail=redact_secrets(str(exc), token)) from exc

    @app.post("/api/import/csv")
    def import_csv(
        file: UploadFile = File(...),
        account_label: str = Form(default="Bank CSV Import"),
        bank_format: str = Form(default="auto"),
        invert_sign: str = Form(default=""),
    ) -> dict[str, Any]:
        raw = _read_bounded_upload(file.file, 20 * 1024 * 1024)
        inv_raw = (invert_sign or "").strip().lower()
        inv_opt: bool | None = None if inv_raw == "" else (inv_raw in {"true", "1", "yes", "on"})
        try:
            parsed = parse_bank_csv(
                raw,
                account_label=account_label,
                bank_format=bank_format,
                invert_sign=inv_opt,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        res = store.upsert_transactions(parsed)
        return {"parsed_count": len(parsed), **res}

    @app.get("/api/transactions")
    def list_transactions(
        year: int | None = Query(default=None, ge=2000, le=2100),
        category: str | None = Query(default=None, max_length=80),
        q: str | None = Query(default=None, max_length=120),
    ) -> dict[str, Any]:
        return {"transactions": store.list_transactions(year=year, category=category, q=q)}

    @app.patch("/api/transactions/{tx_id}")
    def patch_transaction(tx_id: str, body: TransactionPatch) -> dict[str, Any]:
        _check_id(tx_id)
        try:
            updated = store.update_transaction(
                tx_id,
                category=body.category,
                contractor_1099_eligible=body.contractor_1099_eligible,
                notes=body.notes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Transaction not found.")
        return {"transaction": updated}

    @app.get("/api/rules")
    def list_rules() -> dict[str, Any]:
        return {"rules": store.list_rules()}

    @app.post("/api/rules")
    def create_rule(body: RuleCreate) -> dict[str, Any]:
        try:
            rule = store.add_rule(
                body.pattern,
                body.category,
                contractor_1099_eligible=body.contractor_1099_eligible,
                apply_existing=body.apply_existing,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"rule": rule}

    @app.delete("/api/rules/{rule_id}")
    def delete_rule(rule_id: str) -> dict[str, Any]:
        _check_id(rule_id)
        if not store.delete_rule(rule_id):
            raise HTTPException(status_code=404, detail="Rule not found.")
        return {"deleted": True, "id": rule_id}

    @app.get("/api/receipts")
    def list_receipts() -> dict[str, Any]:
        txs = store.list_transactions()
        items = []
        for rec in store.list_receipts():
            rec["candidates"] = rank_receipt_matches(rec, txs)
            items.append(rec)
        return {"receipts": items}

    @app.post("/api/receipts")
    def upload_receipt(
        file: UploadFile = File(...),
        title: str = Form(default=""),
        ocr_engine: str = Form(default="auto"),
    ) -> dict[str, Any]:
        if ocr_engine not in {"auto", "vlm", "tesseract"}:
            raise HTTPException(status_code=400, detail="Invalid ocr_engine.")
        if not upload_sem.acquire(blocking=False):
            raise HTTPException(status_code=429, detail="Another receipt is processing; please wait.")
        receipt_id = uuid.uuid4().hex[:16]
        try:
            raw = _read_bounded_upload(file.file, MAX_UPLOAD_BYTES)
            orig_name = file.filename or "receipt.png"
            rec_dir = safe_vault_path(store.data_dir, receipt_id, subdir="receipts")
            try:
                page_paths = ingest_document(raw, orig_name, rec_dir)
                text_parts: list[str] = []
                notes_parts: list[str] = []
                last_engine = ""
                for p in page_paths[:5]:
                    t, eng, n = _run_receipt_ocr(p, ocr_engine)
                    if t.strip():
                        text_parts.append(t.strip())
                    if n:
                        notes_parts.append(n)
                    last_engine = eng
                rel = str(page_paths[0].relative_to(store.data_dir))
                rec = store.add_receipt(
                    receipt_id=receipt_id,
                    title=title,
                    original_filename=orig_name,
                    image_relpath=rel,
                    ocr_text="\n\n".join(text_parts),
                    ocr_engine=last_engine,
                    ocr_notes=" | ".join(notes_parts)[:400],
                )
            except HTTPException:
                store.remove_receipt_dir(receipt_id)
                raise
            except ValueError as exc:
                store.remove_receipt_dir(receipt_id)
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:
                store.remove_receipt_dir(receipt_id)
                raise HTTPException(status_code=400, detail=f"Could not process receipt: {scrub_surrogates(str(exc))[:160]}") from exc
            rec["candidates"] = rank_receipt_matches(rec, store.list_transactions())
            return {"receipt": rec}
        finally:
            upload_sem.release()

    @app.get("/api/receipts/{receipt_id}/image")
    def get_receipt_image(receipt_id: str):
        _check_id(receipt_id)
        rec = store.get_receipt(receipt_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        img_path = safe_vault_path(store.data_dir, rec["image_relpath"])
        if not img_path.exists():
            raise HTTPException(status_code=404, detail="Receipt image missing.")
        return FileResponse(img_path, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/api/receipts/{receipt_id}/match")
    def match_receipt(receipt_id: str, body: ReceiptMatchRequest) -> dict[str, Any]:
        _check_id(receipt_id)
        if body.transaction_id is not None:
            _check_id(body.transaction_id)
        try:
            rec = store.match_receipt(receipt_id, body.transaction_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not rec:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        return {"receipt": rec}

    @app.delete("/api/receipts/{receipt_id}")
    def delete_receipt(receipt_id: str) -> dict[str, Any]:
        _check_id(receipt_id)
        res = store.delete_receipt(receipt_id)
        if not res["deleted"]:
            if res.get("not_found"):
                raise HTTPException(status_code=404, detail="Receipt not found.")
            raise HTTPException(status_code=500, detail=f"Deletion incomplete: {'; '.join(res.get('warnings') or [])}")
        return {"id": receipt_id, **res}

    @app.get("/api/export/transactions.csv")
    def export_csv(year: int | None = Query(default=None, ge=2000, le=2100)):
        csv_body = export_transactions_csv(store.list_transactions(year=year))
        fname = f"pennledger_transactions_{year or 'all'}.csv"
        return PlainTextResponse(
            csv_body,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
        )

    @app.get("/api/export/cpa.md")
    def export_cpa_md(
        year: int | None = Query(default=None, ge=2000, le=2100),
        federal_rate: str = Query(default="0.22", max_length=12),
        state_rate: str = Query(default="0.0307", max_length=12),
        state_label: str = Query(default="", max_length=32),
    ):
        txs = store.list_transactions(year=year)
        pnl = compute_pnl(txs, year=year)
        try:
            tax = estimate_quarterly_taxes(
                pnl["net_profit_cents"],
                federal_effective_rate=federal_rate,
                state_tax_rate=state_rate,
                state_label=state_label,
                year=year,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        watch = compute_1099_nec_watch(txs, year=year)
        md = build_cpa_markdown(year=year, pnl=pnl, tax=tax, watch_1099=watch)
        fname = f"pennledger_cpa_{year or 'all'}.md"
        return PlainTextResponse(
            md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"},
        )

    @app.get("/api/export/cpa.pdf")
    def export_cpa_pdf(
        year: int | None = Query(default=None, ge=2000, le=2100),
        federal_rate: str = Query(default="0.22", max_length=12),
        state_rate: str = Query(default="0.0307", max_length=12),
        state_label: str = Query(default="", max_length=32),
    ):
        txs = store.list_transactions(year=year)
        pnl = compute_pnl(txs, year=year)
        try:
            tax = estimate_quarterly_taxes(
                pnl["net_profit_cents"],
                federal_effective_rate=federal_rate,
                state_tax_rate=state_rate,
                state_label=state_label,
                year=year,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        watch = compute_1099_nec_watch(txs, year=year)
        exports_dir = store.data_dir / "exports"
        exports_dir.mkdir(parents=True, exist_ok=True)
        prefix_id = uuid.uuid4().hex[:16]
        fd, tmp_name = tempfile.mkstemp(prefix=f"{prefix_id}_", suffix=".pdf", dir=exports_dir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            build_cpa_pdf(year=year, pnl=pnl, tax=tax, watch_1099=watch, out_path=tmp_path)
        except Exception:
            _cleanup_file(tmp_path)
            raise
        return FileResponse(
            tmp_path,
            media_type="application/pdf",
            filename=f"pennledger_cpa_{year or 'all'}.pdf",
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(_cleanup_file, tmp_path),
        )

    @app.exception_handler(LocalOnlyViolationError)
    async def handle_local_violation(_req, exc: LocalOnlyViolationError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
    return app
