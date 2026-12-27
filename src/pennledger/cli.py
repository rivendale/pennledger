"""Command-line interface for PennLedger (loopback-only local web UI)."""

from __future__ import annotations

import argparse
import os

import uvicorn

from pennledger.security import validate_bind_host, validate_local_endpoint


def _cmd_serve(args: argparse.Namespace) -> int:
    host = validate_bind_host(args.host)
    if args.data_dir:
        # Preserve symlinks (do NOT .resolve()) so ensure_data_dir() refuses symlinked roots.
        os.environ["PENNLEDGER_DATA_DIR"] = os.path.abspath(os.path.expanduser(args.data_dir))
    if args.llm_url:
        os.environ["PENNLEDGER_LLM_URL"] = validate_local_endpoint(args.llm_url)
    uvicorn.run(
        "pennledger.app:create_app",
        factory=True,
        host=host,
        port=int(args.port),
        access_log=False,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pennledger", description="Local-first Mercury bookkeeping & CPA-prep organizer.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the loopback-only PennLedger web UI.")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8770)
    p_serve.add_argument("--data-dir", default=None)
    p_serve.add_argument("--llm-url", default=None)
    p_serve.set_defaults(func=_cmd_serve)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
