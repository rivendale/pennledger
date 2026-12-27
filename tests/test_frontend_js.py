"""Static JS hygiene check (syntax + zero innerHTML/eval/inline handlers)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "pennledger" / "static"


def test_frontend_js_and_html_guards() -> None:
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for forbidden in (".innerHTML", ".outerHTML", "document.write(", "eval(", "new Function("):
        assert forbidden not in js, f"Forbidden DOM sink in app.js: {forbidden}"
    for bad_attr in ("onclick=", "onchange=", "onsubmit=", "onload=", "onerror="):
        assert bad_attr not in html.lower(), f"Inline handler in index.html: {bad_attr}"
    if shutil.which("node"):
        proc = subprocess.run(["node", "--check", str(STATIC / "app.js")], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
