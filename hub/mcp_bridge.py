#!/usr/bin/env python3
"""
Engine-agnostic MCP stdio <-> TCP JSON-RPC 2.0 bridge for Palimpsest.

Connects IDEs and CLI AI providers to the active Palim module's DevMCP TCP server,
injecting session authToken and loading offline tool schemas dynamically from the
active module's palim-module.json / toolsManifest without engine-specific hardcoding.
"""

from __future__ import annotations

import argparse
import json
import os
import select
import socket
import sys
from pathlib import Path
from typing import Any, BinaryIO

from hub import HUB_VERSION
from hub.drafts import default_drafts_root, get_draft
from hub.fs_utils import default_hub_data_root
from hub.module_client import MANIFEST_FILENAME, load_module_manifest
from hub.module_manager import ModuleManager

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 27015
DEFAULT_CONNECT_TIMEOUT = 1.0
DEFAULT_IO_TIMEOUT = 35.0
MCP_PROTOCOL_VERSION = "2024-11-05"

DEFAULT_FALLBACK_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "palim://logs/runtime",
        "name": "Runtime Logs",
        "description": "Recent log output captured from the running game/loader",
        "mimeType": "text/plain",
    },
    {
        "uri": "palim://scene/hierarchy",
        "name": "Scene Hierarchy",
        "description": "Current active scene/world object hierarchy",
        "mimeType": "application/json",
    },
    {
        "uri": "palim://game/info",
        "name": "Game Information",
        "description": "Information about the running game process",
        "mimeType": "application/json",
    },
]


def _validate_port(raw_port: Any) -> int:
    if isinstance(raw_port, bool):
        raise ValueError(f"Некорректный порт DevMCP: {raw_port!r}")
    try:
        port_int = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Некорректный порт DevMCP: {raw_port!r}") from exc
    if not (1 <= port_int <= 65535):
        raise ValueError(f"Порт DevMCP вне диапазона 1..65535: {port_int}")
    return port_int


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def load_tools_catalog(
    manifest_path: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None]:
    """Loads (tools, optional_resources) from a module's offline toolsManifest JSON."""
    if manifest_path is None or not manifest_path.is_file():
        return [], None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[palimpsest-mcp] Failed to load tools manifest ({manifest_path}): {exc}", file=sys.stderr)
        return [], None
    if not isinstance(data, dict):
        return [], None
    tools = data.get("tools")
    resources = data.get("resources")
    return (
        tools if isinstance(tools, list) else [],
        resources if isinstance(resources, list) else None,
    )


def build_module_instructions(manifest: dict[str, Any] | None) -> str:
    """Builds engine-agnostic MCP instructions from a module manifest."""
    if not manifest:
        return (
            "Palimpsest MCP bridge provides canonical runtime tools "
            "(get_scene_tree, inspect_obj, execute_script, take_screenshot, get_logs). "
            "If the game is not running yet, launch it from Palimpsest."
        )
    mod_name = str(manifest.get("name") or manifest.get("id") or "Palim Module")
    mod_id = str(manifest.get("id") or "")
    devmcp = manifest.get("devmcp") if isinstance(manifest.get("devmcp"), dict) else {}
    canonical = devmcp.get("canonicalTools")
    tools_str = ", ".join(str(t) for t in canonical) if isinstance(canonical, list) and canonical else (
        "get_scene_tree, inspect_obj, execute_script, take_screenshot, get_logs"
    )
    prefix = str(manifest.get("toolPrefix") or "")
    ext_note = f" and `{prefix}*` extensions" if prefix else ""
    id_part = f" ({mod_id})" if mod_id else ""
    return (
        f"Palimpsest MCP bridge for {mod_name}{id_part}. "
        f"Canonical tools: {tools_str}{ext_note}. "
        "If the game is not running yet, launch it from Palimpsest."
    )


class HubTcpMcpClient:
    """Minimal stdlib TCP JSON-RPC 2.0 client with stale-socket detection and authToken injection."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        timeout: float = DEFAULT_IO_TIMEOUT,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        auth_token: str | None = None,
    ) -> None:
        self.host = host
        self.port = _validate_port(port)
        self.timeout = timeout
        self.connect_timeout = connect_timeout
        clean_tok = (auth_token or "").strip()
        self.auth_token = clean_tok or None
        self._sock: socket.socket | None = None
        self._recv_buf = bytearray()
        self._req_id = 0

    def connect(self) -> bool:
        self.close()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.connect_timeout)
        try:
            sock.connect((self.host, self.port))
            sock.settimeout(self.timeout)
            self._sock = sock
            self._recv_buf.clear()
            return True
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
            self._sock = None
            return False

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._recv_buf.clear()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    def _drop_if_stale(self) -> None:
        if self._sock is None:
            return
        try:
            readable, _, exceptional = select.select([self._sock], [], [self._sock], 0)
        except (OSError, ValueError):
            self.close()
            return
        if exceptional:
            self.close()
            return
        if readable:
            try:
                peek = self._sock.recv(1, socket.MSG_PEEK)
                if not peek:
                    self.close()
            except OSError:
                self.close()

    def raw_request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        auto_connect: bool = True,
        allow_retry: bool = False,
    ) -> dict[str, Any]:
        self._drop_if_stale()
        max_attempts = 2 if auto_connect else 1

        for attempt in range(max_attempts):
            reused = self._sock is not None
            if self._sock is None:
                if not auto_connect:
                    raise ConnectionError("DevMCP socket is not connected")
                if not self.connect():
                    raise ConnectionError(f"Could not connect to DevMCP at {self.host}:{self.port}")
            assert self._sock is not None

            payload: dict[str, Any] = {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": method,
            }
            req_params = dict(params) if isinstance(params, dict) else {}
            if self.auth_token and "authToken" not in req_params:
                req_params["authToken"] = self.auth_token
            if req_params or params is not None:
                payload["params"] = req_params

            raw_msg = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                self._sock.sendall(raw_msg)
            except OSError:
                self.close()
                if auto_connect and reused and attempt + 1 < max_attempts:
                    continue
                raise

            try:
                while b"\n" not in self._recv_buf:
                    chunk = self._sock.recv(8192)
                    if not chunk:
                        raise ConnectionError("DevMCP connection closed before response completed")
                    self._recv_buf.extend(chunk)

                nl_idx = self._recv_buf.index(b"\n")
                raw_line = bytes(self._recv_buf[:nl_idx])
                del self._recv_buf[: nl_idx + 1]
                response = json.loads(raw_line.decode("utf-8", errors="replace"))
            except (OSError, ConnectionError, ValueError):
                self.close()
                if allow_retry and reused and attempt + 1 < max_attempts:
                    continue
                raise

            if not isinstance(response, dict):
                raise ValueError("Invalid JSON-RPC response from DevMCP: expected object")
            return response

        raise ConnectionError(f"Could not complete DevMCP request '{method}' at {self.host}:{self.port}")


class HubMcpStdioBridge:
    """Universal stdio <-> TCP JSON-RPC 2.0 MCP bridge for Palimpsest."""

    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        auth_token: str | None = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
        io_timeout: float = DEFAULT_IO_TIMEOUT,
        module_manifest: dict[str, Any] | None = None,
        tools_manifest_path: Path | None = None,
        fallback_tools: list[dict[str, Any]] | None = None,
        fallback_resources: list[dict[str, Any]] | None = None,
        instructions: str | None = None,
        log_stream: Any = None,
    ) -> None:
        self.host = host
        self.port = _validate_port(port)
        self.module_manifest = module_manifest
        loaded_tools, loaded_resources = load_tools_catalog(tools_manifest_path)
        self._fallback_tools = list(fallback_tools) if fallback_tools is not None else loaded_tools
        self._fallback_resources = (
            list(fallback_resources)
            if fallback_resources is not None
            else (loaded_resources if loaded_resources is not None else list(DEFAULT_FALLBACK_RESOURCES))
        )
        self._instructions = instructions if instructions is not None else build_module_instructions(module_manifest)
        self._server_name = str((module_manifest or {}).get("name") or "Palimpsest MCP")
        self._server_version = str((module_manifest or {}).get("version") or HUB_VERSION)
        self._cached_tools: list[dict[str, Any]] | None = None
        self._log = log_stream if log_stream is not None else sys.stderr
        self._client = HubTcpMcpClient(
            host=self.host,
            port=self.port,
            timeout=io_timeout,
            connect_timeout=connect_timeout,
            auth_token=auth_token,
        )

    def _log_msg(self, message: str) -> None:
        try:
            self._log.write(f"[palimpsest-mcp-bridge] {message}\n")
            self._log.flush()
        except Exception:
            pass

    def close(self) -> None:
        self._client.close()

    def _forward_rpc(
        self,
        req_id: Any,
        method: str,
        params: Any,
        *,
        allow_retry: bool,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        clean_params = params if isinstance(params, dict) else ({} if params is None else None)
        if clean_params is None:
            return None, _jsonrpc_error(req_id, -32602, f"Invalid params for {method}: expected object")
        resp = self._client.raw_request(method, clean_params, auto_connect=True, allow_retry=allow_retry)
        err = resp.get("error")
        if err is not None:
            if isinstance(err, dict):
                raw_code = err.get("code", -32603)
                code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else -32603
                msg = str(err.get("message", f"DevMCP {method} error"))
            else:
                code = -32603
                msg = str(err)
            return None, _jsonrpc_error(req_id, code, msg)

        result = resp.get("result")
        if not isinstance(result, dict):
            raise ValueError(f"Invalid DevMCP response for {method}: expected object result")
        return result, None

    def _offline_tool_error(self, req_id: Any, reason: str) -> dict[str, Any]:
        msg = (
            f"Game is not running or DevMCP is unreachable ({reason}) at {self.host}:{self.port}. "
            "Launch the game from Palimpsest and retry."
        )
        return _jsonrpc_result(
            req_id,
            {
                "content": [{"type": "text", "text": msg}],
                "isError": True,
            },
        )

    def _handle_initialize(self, req_id: Any) -> dict[str, Any]:
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                    "logging": {},
                },
                "serverInfo": {
                    "name": self._server_name,
                    "version": self._server_version,
                },
                "instructions": self._instructions,
            },
        )

    def _handle_tools_list(self, req_id: Any, params: Any) -> dict[str, Any]:
        try:
            result, err_resp = self._forward_rpc(req_id, "tools/list", params, allow_retry=True)
            if err_resp is not None:
                return err_resp
            assert result is not None
            tools = result.get("tools")
            if isinstance(tools, list):
                self._cached_tools = tools
                return _jsonrpc_result(req_id, {"tools": tools})
            self._log_msg("Invalid tools/list payload (missing tools list); serving cached/manifest tools.")
        except (OSError, ConnectionError, ValueError) as exc:
            self._log_msg(f"Game offline/invalid during tools/list ({exc}); serving cached/manifest tools.")

        fallback = self._cached_tools if self._cached_tools is not None else self._fallback_tools
        return _jsonrpc_result(req_id, {"tools": fallback})

    def _handle_tools_call(self, req_id: Any, params: Any) -> dict[str, Any]:
        try:
            result, err_resp = self._forward_rpc(req_id, "tools/call", params, allow_retry=False)
            if err_resp is not None:
                return err_resp
            assert result is not None
            return _jsonrpc_result(req_id, result)
        except ValueError as exc:
            self._log_msg(f"Invalid tools/call response ({exc})")
            return _jsonrpc_error(req_id, -32603, str(exc))
        except (OSError, ConnectionError) as exc:
            self._log_msg(f"tools/call failed ({exc})")
            return self._offline_tool_error(req_id, str(exc))

    def _handle_resources_list(self, req_id: Any, params: Any) -> dict[str, Any]:
        try:
            result, err_resp = self._forward_rpc(req_id, "resources/list", params, allow_retry=True)
            if err_resp is not None:
                return err_resp
            assert result is not None
            return _jsonrpc_result(req_id, result)
        except (OSError, ConnectionError, ValueError):
            return _jsonrpc_result(req_id, {"resources": self._fallback_resources})

    def _handle_resources_read(self, req_id: Any, params: Any) -> dict[str, Any]:
        try:
            result, err_resp = self._forward_rpc(req_id, "resources/read", params, allow_retry=True)
            if err_resp is not None:
                return err_resp
            assert result is not None
            return _jsonrpc_result(req_id, result)
        except ValueError as exc:
            return _jsonrpc_error(req_id, -32603, str(exc))
        except (OSError, ConnectionError) as exc:
            return _jsonrpc_error(
                req_id,
                -32000,
                f"Game is offline or DevMCP is unreachable at {self.host}:{self.port}: {exc}",
            )

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, -32600, "Invalid JSON-RPC request: expected object")

        req_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if req_id is None:
                return None
            return _jsonrpc_error(req_id, -32600, "Invalid JSON-RPC request: missing method")

        if "id" not in msg or req_id is None:
            return None

        params = msg.get("params")
        if method == "initialize":
            return self._handle_initialize(req_id)
        if method == "ping":
            return _jsonrpc_result(req_id, {})
        if method == "tools/list":
            return self._handle_tools_list(req_id, params)
        if method == "tools/call":
            return self._handle_tools_call(req_id, params)
        if method == "resources/list":
            return self._handle_resources_list(req_id, params)
        if method == "resources/read":
            return self._handle_resources_read(req_id, params)

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def handle_raw_line(self, raw_line: bytes) -> bytes | None:
        text = raw_line.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        try:
            msg = json.loads(text)
        except json.JSONDecodeError as exc:
            self._log_msg(f"Parse error: {exc}")
            err = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
            return (json.dumps(err, ensure_ascii=False) + "\n").encode("utf-8")

        response = self.handle_message(msg)
        if response is None:
            return None
        return (json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8")

    def run_stdio(self, stdin_stream: BinaryIO | None = None, stdout_stream: BinaryIO | None = None) -> int:
        in_stream = stdin_stream if stdin_stream is not None else sys.stdin.buffer
        out_stream = stdout_stream if stdout_stream is not None else sys.stdout.buffer

        self._log_msg(
            f"Ready (target={self.host}:{self.port}, server={self._server_name}, fallback_tools={len(self._fallback_tools)})"
        )
        try:
            while True:
                raw_line = in_stream.readline()
                if not raw_line:
                    break
                out_bytes = self.handle_raw_line(raw_line)
                if out_bytes is not None:
                    out_stream.write(out_bytes)
                    out_stream.flush()
        finally:
            self.close()
        return 0


def resolve_hub_bridge_target(
    *,
    draft_id: str | None = None,
    hub_root: Path | None = None,
    module_id: str | None = None,
    module_dir: Path | None = None,
    explicit_host: str | None = None,
    explicit_port: int | None = None,
    explicit_token: str | None = None,
    explicit_tools_manifest: Path | None = None,
) -> dict[str, Any]:
    """Resolves bridge target parameters from draft, module manifest, env vars, and explicit flags."""
    resolved_hub = (hub_root or default_hub_data_root()).expanduser().resolve()
    draft_data: dict[str, Any] | None = None
    target_module_id = (module_id or "").strip() or None

    if draft_id:
        draft_data = get_draft(draft_id, drafts_root=default_drafts_root(resolved_hub))
        if not target_module_id:
            target_module_id = str(draft_data.get("module_id") or "").strip() or None

    manifest: dict[str, Any] | None = None
    resolved_mod_dir: Path | None = None
    if module_dir is not None:
        resolved_mod_dir = module_dir.expanduser().resolve()
        manifest = load_module_manifest(resolved_mod_dir / MANIFEST_FILENAME)
    else:
        mgr = ModuleManager(hub_root=resolved_hub)
        entries = mgr.resolve_modules()
        if target_module_id and target_module_id in entries:
            resolved_mod_dir = entries[target_module_id]["module_root"]
            manifest = entries[target_module_id]["manifest"]
        elif len(entries) == 1:
            only = next(iter(entries.values()))
            resolved_mod_dir = only["module_root"]
            manifest = only["manifest"]
        elif target_module_id:
            raise KeyError(f"Модуль '{target_module_id}' не найден в Palimpsest.")

    tools_manifest_path: Path | None = None
    if explicit_tools_manifest is not None:
        tools_manifest_path = explicit_tools_manifest.expanduser().resolve()
        if not tools_manifest_path.is_file():
            raise FileNotFoundError(f"Файл каталога инструментов не найден: {tools_manifest_path}")
    elif manifest and resolved_mod_dir is not None:
        rel_tools = str((manifest.get("devmcp") or {}).get("toolsManifest") or "").strip()
        if rel_tools:
            cand_tools = (resolved_mod_dir / rel_tools).resolve()
            if cand_tools.is_relative_to(resolved_mod_dir) and cand_tools.is_file():
                tools_manifest_path = cand_tools

    env_host = os.environ.get("PALIM_DEVMCP_HOST", "").strip()
    env_port = os.environ.get("PALIM_DEVMCP_PORT", "").strip()
    env_token = os.environ.get("PALIM_DEVMCP_TOKEN", "").strip()

    host = (explicit_host or "").strip() or env_host or DEFAULT_HOST
    if explicit_port is not None:
        raw_port: Any = explicit_port
    elif env_port:
        raw_port = env_port
    elif draft_data and draft_data.get("devmcp_port") is not None:
        raw_port = draft_data["devmcp_port"]
    elif manifest and (manifest.get("devmcp") or {}).get("defaultPort") is not None:
        raw_port = manifest["devmcp"]["defaultPort"]
    else:
        raw_port = DEFAULT_PORT

    token = (
        (explicit_token or "").strip()
        or env_token
        or (str(draft_data.get("devmcp_token") or "").strip() if draft_data else "")
        or None
    )

    return {
        "host": host,
        "port": _validate_port(raw_port),
        "auth_token": token,
        "hub_root": resolved_hub,
        "draft": draft_data,
        "module_root": resolved_mod_dir,
        "manifest": manifest,
        "tools_manifest_path": tools_manifest_path,
    }


def build_hub_mcp_config_snippet(
    *,
    draft_id: str | None = None,
    hub_root: Path | None = None,
    module_id: str | None = None,
    module_dir: Path | None = None,
    host: str | None = None,
    port: int | None = None,
    python_exe: str | None = None,
    entry_script: Path | None = None,
) -> dict[str, Any]:
    """Builds an IDE/CLI mcp_config.json snippet pointing to Palimpsest's unified stdio bridge."""
    hub_entry = (entry_script or (Path(__file__).resolve().parents[1] / "palimpsest.py")).resolve()
    args = ["-u", str(hub_entry), "mcp"]
    if draft_id:
        args.extend(["--draft", draft_id])
    if hub_root is not None:
        args.extend(["--hub-root", str(hub_root.expanduser().resolve())])
    if module_id and not draft_id:
        args.extend(["--module", module_id])
    if module_dir is not None and not draft_id:
        args.extend(["--module-dir", str(module_dir.expanduser().resolve())])
    if host:
        args.extend(["--host", host])
    if port is not None:
        args.extend(["--port", str(_validate_port(port))])

    return {
        "mcpServers": {
            "palim-devmcp": {
                "command": python_exe or sys.executable,
                "args": args,
            }
        }
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Универсальный MCP stdio <-> TCP мост Palimpsest.")
    parser.add_argument("--draft", type=str, default=None, help="ID черновика в Palimpsest")
    parser.add_argument("--hub-root", type=Path, default=None, help="Корневая папка данных Palimpsest")
    parser.add_argument("--module", type=str, default=None, help="ID активного модуля Palim")
    parser.add_argument("--module-dir", type=Path, default=None, help="Явный путь к каталогу модуля Palim")
    parser.add_argument("--tools-manifest", type=Path, default=None, help="Путь к JSON-каталогу инструментов")
    parser.add_argument("--host", type=str, default=None, help="TCP хост DevMCP (по умолчанию 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="TCP порт DevMCP")
    parser.add_argument("--token", type=str, default=None, help="Токен сессии DevMCP (или PALIM_DEVMCP_TOKEN)")
    parser.add_argument("--print-config", action="store_true", help="Вывести JSON-конфиг MCP для IDE и выйти")
    parser.add_argument("--json", action="store_true", help="Вывести машиночитаемый JSON-ответ для --print-config")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        target = resolve_hub_bridge_target(
            draft_id=args.draft,
            hub_root=args.hub_root,
            module_id=args.module,
            module_dir=args.module_dir,
            explicit_host=args.host,
            explicit_port=args.port,
            explicit_token=args.token,
            explicit_tools_manifest=args.tools_manifest,
        )
    except (FileNotFoundError, KeyError, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "command": "mcp", "error": str(exc)}, ensure_ascii=True, indent=2))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)

    if args.print_config:
        snippet = build_hub_mcp_config_snippet(
            draft_id=args.draft,
            hub_root=args.hub_root,
            module_id=args.module,
            module_dir=args.module_dir,
            host=args.host,
            port=args.port,
        )
        out_payload: Any = {"ok": True, "command": "mcp", "config": snippet} if args.json else snippet
        sys.stdout.buffer.write((json.dumps(out_payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()
        sys.exit(0)

    bridge = HubMcpStdioBridge(
        host=target["host"],
        port=target["port"],
        auth_token=target["auth_token"],
        module_manifest=target["manifest"],
        tools_manifest_path=target["tools_manifest_path"],
    )
    sys.exit(bridge.run_stdio())


if __name__ == "__main__":
    main()
