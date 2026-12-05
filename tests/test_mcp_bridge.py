#!/usr/bin/env python3
"""Unit and integration tests for Hub's generalized stdio <-> TCP MCP bridge."""

from __future__ import annotations

import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from hub.drafts import create_draft
from hub.mcp_bridge import (
    DEFAULT_FALLBACK_RESOURCES,
    HubMcpStdioBridge,
    build_hub_mcp_config_snippet,
    resolve_hub_bridge_target,
)
from hub.module_client import MANIFEST_FILENAME
from hub.module_manager import ModuleManager


class _AuthMockTcpMcpServer:
    """Newline-delimited TCP JSON-RPC server enforcing authToken on protected methods."""

    def __init__(self, required_token: str | None = None) -> None:
        self.required_token = required_token
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self.requests: list[dict] = []
        self._stop = threading.Event()
        self._clients: list[socket.socket] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _AuthMockTcpMcpServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        for cs in list(self._clients):
            try:
                cs.close()
            except OSError:
                pass
        try:
            self._sock.close()
        except OSError:
            pass
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            self._clients.append(conn)
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        buf = bytearray()
        conn.settimeout(0.5)
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(4096)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                buf.extend(chunk)
                while b"\n" in buf:
                    nl = buf.index(b"\n")
                    line = bytes(buf[:nl]).decode("utf-8", errors="replace").strip()
                    del buf[: nl + 1]
                    if not line:
                        continue
                    req = json.loads(line)
                    self.requests.append(req)
                    resp = self._dispatch(req)
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _dispatch(self, req: dict) -> dict:
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if self.required_token and method not in ("initialize", "ping"):
            if params.get("authToken") != self.required_token:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32001, "message": "Unauthorized: invalid authToken"},
                }
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": [
                        {"name": "get_scene_tree", "description": "Live tree", "inputSchema": {"type": "object"}},
                        {"name": "godot_inspect_node", "description": "Ext", "inputSchema": {"type": "object"}},
                    ]
                },
            }
        if method == "tools/call":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"called:{params.get('name')}"}], "isError": False},
            }
        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"resources": [{"uri": "palim://logs/runtime", "name": "Logs"}]},
            }
        if method == "resources/read":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"contents": [{"uri": params.get("uri"), "mimeType": "text/plain", "text": "ok-log"}]},
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}


def _write_generic_module(root: Path, *, supports_token: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "mod.py").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "cmd = argv[0]\n"
        "def flag(name, default=None):\n"
        "    return argv[argv.index(name) + 1] if name in argv else default\n"
        "if cmd == 'detect':\n"
        "    gdir = Path(flag('--game-dir'))\n"
        "    print(json.dumps({'ok': True, 'command': 'detect', 'supported': True, 'engine': 'godot', 'runtime': 'godot4', 'unity_version': '4.3', 'game_name': gdir.name, 'exe_name': f'{gdir.name}.exe', 'arch': 'x64', 'suggested_mod_name': f'{gdir.name}Mod'}))\n"
        "elif cmd == 'sandbox':\n"
        "    act = argv[1]\n"
        "    sb = Path(flag('--sandbox-dir') or (Path(flag('--sandbox-root')) / f\"{flag('--game-name', 'Game')}_{flag('--suffix', '01')}\"))\n"
        "    if act == 'estimate':\n"
        "        print(json.dumps({'ok': True, 'command': 'sandbox', 'action': 'estimate', 'sandbox_dir': str(sb), 'effective_mode': 'copy', 'enough_space': True, 'estimated_bytes': 10, 'game_size_bytes': 10, 'remaining_bytes': 9999}))\n"
        "    elif act == 'create':\n"
        "        sb.mkdir(parents=True, exist_ok=True)\n"
        "        print(json.dumps({'ok': True, 'command': 'sandbox', 'action': 'create', 'sandbox_dir': str(sb), 'effective_mode': 'copy'}))\n"
        "    elif act == 'remove':\n"
        "        print(json.dumps({'ok': True, 'command': 'sandbox', 'action': 'remove', 'removed': True}))\n"
        "elif cmd == 'prereqs':\n"
        "    print(json.dumps({'ok': True, 'command': 'prereqs', 'token_seen': flag('--token'), 'dotnet_sdk': {'installed': True, 'meets_requirement': True, 'version': '8.0'}}))\n"
        "elif cmd == 'init':\n"
        "    ws = Path(flag('--target'))\n"
        "    ws.mkdir(parents=True, exist_ok=True)\n"
        "    (ws / 'palim.profile.yaml').write_text('schema_version: 1\\n', encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'command': 'init', 'target': str(ws)}))\n",
        encoding="utf-8",
    )
    tools = {
        "tools": [
            {"name": "get_scene_tree", "description": "Fallback Godot tree", "inputSchema": {"type": "object"}},
            {"name": "godot_list_nodes", "description": "Fallback Godot nodes", "inputSchema": {"type": "object"}},
        ]
    }
    (root / "godot_tools.json").write_text(json.dumps(tools), encoding="utf-8")
    manifest = {
        "id": "palim-godot",
        "name": "Palim: Godot",
        "version": "1.2.3",
        "contractVersion": "1.0",
        "minHubVersion": "0.1.0",
        "engine": "godot",
        "toolPrefix": "godot_",
        "entrypoint": {"runtime": "python", "script": "mod.py"},
        "commands": ["version", "detect", "prereqs", "sandbox", "init"],
        "supportedRuntimes": ["godot4"],
        "devmcp": {
            "defaultPort": 27045,
            "portRange": [27045, 27060],
            "protocolVersion": "2024-11-05",
            "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
            "toolsManifest": "godot_tools.json",
            "supportsAuthToken": supports_token,
        },
    }
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


class HubMcpBridgeTests(unittest.TestCase):
    def test_bridge_token_auth_offline_fallback_and_zero_unity_hardcode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_root = root / "Hub"
            mod_dir = _write_generic_module(root / "GodotMod", supports_token=True)
            mgr = ModuleManager(hub_root=hub_root, auto_discover_siblings=False)
            mgr.set_dev_override(mod_dir)

            game_dir = root / "Games" / "GodotDemo"
            game_dir.mkdir(parents=True)
            draft = create_draft(
                game_dir,
                manager=mgr,
                sandbox_root=root / "Sandboxes",
                save_mode="none",
                run_index=False,
                drafts_root=hub_root / "drafts",
            )
            token = draft["devmcp_token"]
            self.assertTrue(token and len(token) >= 16)
            self.assertEqual(draft["environment"]["token_seen"], token)

            target = resolve_hub_bridge_target(draft_id=draft["draft_id"], hub_root=hub_root)
            self.assertEqual(target["port"], draft["devmcp_port"])
            self.assertEqual(target["auth_token"], token)
            self.assertEqual(target["tools_manifest_path"], (mod_dir / "godot_tools.json").resolve())

            # 1. Offline bridge uses toolsManifest and engine-agnostic instructions/resources
            bridge_offline = HubMcpStdioBridge(
                host="127.0.0.1",
                port=target["port"],
                auth_token=token,
                module_manifest=target["manifest"],
                tools_manifest_path=target["tools_manifest_path"],
                connect_timeout=0.2,
                io_timeout=0.5,
                log_stream=io.StringIO(),
            )
            init_resp = bridge_offline.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            assert init_resp is not None
            info = init_resp["result"]["serverInfo"]
            self.assertEqual(info, {"name": "Palim: Godot", "version": "1.2.3"})
            self.assertNotIn("unity", init_resp["result"]["instructions"].lower())
            self.assertIn("godot_", init_resp["result"]["instructions"])

            tools_off = bridge_offline.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            assert tools_off is not None
            self.assertEqual([t["name"] for t in tools_off["result"]["tools"]], ["get_scene_tree", "godot_list_nodes"])

            res_off = bridge_offline.handle_message({"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
            assert res_off is not None
            self.assertEqual(res_off["result"]["resources"], DEFAULT_FALLBACK_RESOURCES)

            call_off = bridge_offline.handle_message(
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_scene_tree", "arguments": {}}}
            )
            assert call_off is not None
            self.assertTrue(call_off["result"]["isError"])
            self.assertNotIn("unity", call_off["result"]["content"][0]["text"].lower())
            bridge_offline.close()

            # 2. Online server requiring token: wrong token rejected (-32001), right token succeeds
            with _AuthMockTcpMcpServer(required_token=token) as srv:
                bad_bridge = HubMcpStdioBridge(
                    host="127.0.0.1",
                    port=srv.port,
                    auth_token="wrong-token",
                    module_manifest=target["manifest"],
                    tools_manifest_path=target["tools_manifest_path"],
                    log_stream=io.StringIO(),
                )
                bad_resp = bad_bridge.handle_message({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
                assert bad_resp is not None
                self.assertEqual(bad_resp["error"]["code"], -32001)
                bad_bridge.close()

                ok_bridge = HubMcpStdioBridge(
                    host="127.0.0.1",
                    port=srv.port,
                    auth_token=token,
                    module_manifest=target["manifest"],
                    tools_manifest_path=target["tools_manifest_path"],
                    log_stream=io.StringIO(),
                )
                ok_tools = ok_bridge.handle_message({"jsonrpc": "2.0", "id": 11, "method": "tools/list"})
                assert ok_tools is not None
                self.assertEqual([t["name"] for t in ok_tools["result"]["tools"]], ["get_scene_tree", "godot_inspect_node"])
                ok_call = ok_bridge.handle_message(
                    {"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "get_scene_tree", "arguments": {}}}
                )
                assert ok_call is not None
                self.assertEqual(ok_call["result"]["content"][0]["text"], "called:get_scene_tree")
                ok_read = ok_bridge.handle_message(
                    {"jsonrpc": "2.0", "id": 13, "method": "resources/read", "params": {"uri": "palim://logs/runtime"}}
                )
                assert ok_read is not None
                self.assertEqual(ok_read["result"]["contents"][0]["text"], "ok-log")
                ok_bridge.close()

            # 3. CLI palimpsest.py mcp --print-config works outside repo root
            entry_script = Path(__file__).resolve().parents[1] / "palimpsest.py"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(entry_script),
                    "mcp",
                    "--draft",
                    draft["draft_id"],
                    "--hub-root",
                    str(hub_root),
                    "--print-config",
                    "--json",
                ],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            srv_args = payload["config"]["mcpServers"]["palim-devmcp"]["args"]
            self.assertIn("mcp", srv_args)
            self.assertIn(draft["draft_id"], srv_args)

            snippet = build_hub_mcp_config_snippet(draft_id=draft["draft_id"], hub_root=hub_root)
            self.assertEqual(snippet["mcpServers"]["palim-devmcp"]["args"][1:3], [str(entry_script.resolve()), "mcp"])


if __name__ == "__main__":
    unittest.main()
