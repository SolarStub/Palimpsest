#!/usr/bin/env python3
"""
Standalone WebView2 desktop launcher for Palimpsest.

Uses pywebview (Microsoft Edge WebView2 on Windows) as primary GUI shell with
PalimUiApi exposed via js_api. When pywebview is absent in a local dev Python,
falls back to an authenticated localhost HTTP bridge + Edge App mode / browser.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from hub.fs_utils import default_hub_data_root
from hub.ui.api import PalimUiApi

ASSETS_DIR = Path(__file__).resolve().parent / "ui" / "assets"


def _dispatch_api_call(api: PalimUiApi, method_name: str, args: list[Any]) -> dict[str, Any]:
    if method_name.startswith("_") or method_name in ("attach_window",):
        return {"ok": False, "error": f"Недопустимый метод API: {method_name}"}
    fn = getattr(api, method_name, None)
    if fn is None or not callable(fn):
        return {"ok": False, "error": f"Метод API не найден: {method_name}"}
    return fn(*args)


def create_http_bridge_server(
    api: PalimUiApi,
    *,
    assets_dir: Path | None = None,
) -> tuple[ThreadingHTTPServer, str, str]:
    """Starts an authenticated localhost HTTP bridge serving UI assets and PalimUiApi."""
    ui_root = (assets_dir or ASSETS_DIR).resolve()
    token = secrets.token_hex(24)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            rel = unquote(parsed.path.lstrip("/")) or "index.html"
            target = (ui_root / rel).resolve()
            if not target.is_relative_to(ui_root) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            content = target.read_bytes()
            if target.name == "index.html":
                html_text = content.decode("utf-8", errors="replace")
                inject = f"<script>window.__PALIM_TOKEN__ = {json.dumps(token)};</script></head>"
                html_text = html_text.replace("</head>", inject, 1)
                content = html_text.encode("utf-8")
            ctype, _ = mimetypes.guess_type(str(target))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/api/"):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if self.headers.get("X-Palim-Token", "") != token:
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "Invalid session token"})
                return
            method_name = unquote(parsed.path[len("/api/") :]).strip("/")
            raw_len = self.headers.get("Content-Length", "0") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Invalid Content-Length"})
                return
            if length < 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Negative Content-Length"})
                return
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
                args = payload.get("args") if isinstance(payload, dict) else []
                if not isinstance(args, list):
                    args = []
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return
            result = _dispatch_api_call(api, method_name, args)
            self._send_json(HTTPStatus.OK, result)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/index.html"
    return server, url, token


def _find_edge_executable() -> str | None:
    if os.name != "nt":
        return shutil.which("microsoft-edge")
    which_edge = shutil.which("msedge")
    if which_edge:
        return which_edge
    for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(env_key, "").strip()
        if not base:
            continue
        cand = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if cand.is_file():
            return str(cand)
    return None


def _safe_stderr(msg: str) -> None:
    if sys.stderr is not None:
        print(msg, file=sys.stderr)


def run_launcher(
    *,
    hub_root: Path | None = None,
    module_root: Path | None = None,
    force_http: bool = False,
) -> int:
    index_html = ASSETS_DIR / "index.html"
    if not index_html.is_file():
        _safe_stderr(f"[ERROR] Ресурсы WebView2 UI не найдены: {index_html}")
        return 1

    api = PalimUiApi(
        hub_root=(hub_root or default_hub_data_root()).resolve(),
        module_root=module_root,
    )

    if not force_http:
        try:
            import webview  # type: ignore[import-not-found]

            window = webview.create_window(
                "Palimpsest — Мастер модов",
                url=str(index_html),
                js_api=api,
                width=1160,
                height=780,
                min_size=(880, 620),
                background_color="#0f1218",
            )
            api.attach_window(window)
            webview.start(gui="edgechromium" if os.name == "nt" else None)
            return 0
        except ImportError:
            pass
        except Exception as exc:  # noqa: BLE001
            _safe_stderr(f"[WARN] WebView2 (pywebview) недоступен ({exc}); переход на локальное окно Edge.")

    server, url, _ = create_http_bridge_server(api)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    edge_exe = _find_edge_executable()
    try:
        if edge_exe:
            with tempfile.TemporaryDirectory(prefix="palim_edge_") as edge_profile:
                proc = subprocess.Popen(
                    [
                        edge_exe,
                        f"--app={url}",
                        f"--user-data-dir={edge_profile}",
                        "--no-first-run",
                        "--window-size=1160,780",
                    ]
                )
                proc.wait()
        else:
            if sys.stdout is not None:
                print(f"[Palimpsest] Откройте в браузере: {url}")
            webbrowser.open(url)
            if sys.stdin is not None and sys.stdin.isatty():
                input("Нажмите Enter для завершения Palimpsest...\n")
            else:
                threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Palimpsest — десктопная оболочка для модулей Palim.")
    parser.add_argument("--hub-root", type=Path, default=None, help="Корневая папка данных Hub (по умолчанию LocalAppData/Palimpsest)")
    parser.add_argument("--module-dir", type=Path, default=None, help="Локальный путь dev-override модуля")
    parser.add_argument("--http", action="store_true", help="Принудительно запустить локальный HTTP-мост вместо pywebview")
    args = parser.parse_args(argv)
    sys.exit(run_launcher(hub_root=args.hub_root, module_root=args.module_dir, force_http=args.http))


if __name__ == "__main__":
    main()
