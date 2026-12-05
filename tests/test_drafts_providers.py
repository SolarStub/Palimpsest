#!/usr/bin/env python3
"""Unit tests for hub.drafts and hub.providers (strict CLI+JSON isolation)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub.drafts import create_draft, delete_draft, get_draft, list_drafts, update_draft
from hub.module_client import MANIFEST_FILENAME
from hub.module_manager import ModuleManager
from hub.providers import BRIEF_FILENAME, detect_all_providers, get_provider


def _write_mock_engine_module(root: Path, *, fail_on_init: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "mock_mod.py").write_text(
        "import json, shutil, sys\n"
        "from pathlib import Path\n"
        "argv = sys.argv[1:]\n"
        "cmd = argv[0]\n"
        "def flag(name, default=None):\n"
        "    return argv[argv.index(name) + 1] if name in argv else default\n"
        "if cmd == 'detect':\n"
        "    gdir = Path(flag('--game-dir'))\n"
        "    print(json.dumps({'ok': True, 'command': 'detect', 'supported': True, 'engine': 'mock', 'runtime': 'mono', 'unity_version': '2022.3', 'game_name': gdir.name, 'exe_name': f'{gdir.name}.exe', 'arch': 'x64', 'suggested_mod_name': f'{gdir.name}Mod'}))\n"
        "elif cmd == 'sandbox':\n"
        "    act = argv[1]\n"
        "    sb = Path(flag('--sandbox-dir') or (Path(flag('--sandbox-root')) / f\"{flag('--game-name', 'Game')}_{flag('--suffix', '01')}\"))\n"
        "    if act == 'estimate':\n"
        "        print(json.dumps({'ok': True, 'command': 'sandbox', 'action': 'estimate', 'sandbox_dir': str(sb), 'effective_mode': 'copy', 'enough_space': True, 'estimated_bytes': 100, 'game_size_bytes': 100, 'remaining_bytes': 999999}))\n"
        "    elif act == 'create':\n"
        "        sb.mkdir(parents=True, exist_ok=True)\n"
        "        (sb / 'sandbox.marker').write_text('ok', encoding='utf-8')\n"
        "        print(json.dumps({'ok': True, 'command': 'sandbox', 'action': 'create', 'sandbox_dir': str(sb), 'effective_mode': 'copy', 'steam_appid': '777'}))\n"
        "    elif act == 'remove':\n"
        "        if sb.exists():\n"
        "            shutil.rmtree(sb)\n"
        "        print(json.dumps({'ok': True, 'command': 'sandbox', 'action': 'remove', 'removed': True}))\n"
        "elif cmd == 'prereqs':\n"
        "    print(json.dumps({'ok': True, 'command': 'prereqs', 'dotnet_sdk': {'installed': True, 'meets_requirement': True, 'version': '8.0.1'}}))\n"
        "elif cmd == 'init':\n"
        + (
            "    print(json.dumps({'ok': False, 'command': 'init', 'code': 'INIT_FAIL', 'error': 'simulated init boom'})); sys.exit(1)\n"
            if fail_on_init
            else (
                "    ws = Path(flag('--target'))\n"
                "    ws.mkdir(parents=True, exist_ok=True)\n"
                "    (ws / 'palim.profile.yaml').write_text('schema_version: 1\\n', encoding='utf-8')\n"
                "    print(json.dumps({'ok': True, 'command': 'init', 'target': str(ws)}))\n"
            )
        )
        + "elif cmd == 'saves':\n"
        "    act = argv[1]\n"
        "    ddir = Path(flag('--draft-dir'))\n"
        "    if act == 'prepare':\n"
        "        (ddir / 'saves_backup_meta.json').write_text('{\"backed_up\": true}', encoding='utf-8')\n"
        "        print(json.dumps({'ok': True, 'command': 'saves', 'action': 'prepare', 'backup_created': True, 'active_save_dir': flag('--save-dir')}))\n"
        "    elif act == 'status':\n"
        "        has_b = (ddir / 'saves_backup_meta.json').is_file()\n"
        "        print(json.dumps({'ok': True, 'command': 'saves', 'action': 'status', 'has_backup': has_b}))\n"
        "    elif act == 'restore':\n"
        "        print(json.dumps({'ok': True, 'command': 'saves', 'action': 'restore', 'restored': True}))\n"
        "elif cmd == 'mcp':\n"
        "    ws = flag('--workspace')\n"
        "    print(json.dumps({'ok': True, 'command': 'mcp', 'config': {'mcpServers': {'palim-devmcp': {'command': 'python', 'args': ['-u', 'bridge.py', '--workspace', ws]}}}}))\n",
        encoding="utf-8",
    )
    manifest = {
        "id": "palim-mock",
        "name": "Palim: Mock",
        "version": "0.1.0",
        "contractVersion": "1.0",
        "minHubVersion": "0.1.0",
        "engine": "mock",
        "toolPrefix": "mock_",
        "entrypoint": {"runtime": "python", "script": "mock_mod.py"},
        "commands": ["version", "detect", "prereqs", "sandbox", "saves", "init", "mcp"],
        "supportedRuntimes": ["mock-v1"],
        "devmcp": {
            "defaultPort": 27020,
            "portRange": [27020, 27030],
            "protocolVersion": "2024-11-05",
            "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
            "toolsManifest": "tools.json",
        },
    }
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


class DraftsAndProvidersTests(unittest.TestCase):
    def test_draft_crud_port_cascade_rollback_and_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_root = root / "Hub"
            mod_dir = _write_mock_engine_module(root / "MockMod")
            mgr = ModuleManager(hub_root=hub_root, auto_discover_siblings=False)
            mgr.set_dev_override(mod_dir)

            game_dir = root / "Games" / "StarGame"
            game_dir.mkdir(parents=True)
            save_dir = root / "Saves" / "StarGame"
            save_dir.mkdir(parents=True)
            sb_root = root / "Sandboxes"

            d1 = create_draft(
                game_dir,
                manager=mgr,
                sandbox_root=sb_root,
                save_dir=save_dir,
                save_mode="clean",
                brief_text="Test idea",
            )
            d2 = create_draft(
                game_dir,
                manager=mgr,
                sandbox_root=sb_root,
                save_mode="none",
            )
            self.assertNotEqual(d1["devmcp_port"], d2["devmcp_port"])
            self.assertTrue(d1["has_saves_backup"])
            self.assertEqual(len(list_drafts(drafts_root=hub_root / "drafts")), 2)

            upd = update_draft(d1["draft_id"], {"brief_text": "Updated idea"}, drafts_root=hub_root / "drafts")
            self.assertEqual(upd["brief_text"], "Updated idea")
            self.assertEqual(get_draft(d1["draft_id"], drafts_root=hub_root / "drafts")["module_id"], "palim-mock")

            # Provider launch via CLI+JSON mcp --print-config
            with mock.patch("hub.providers.shutil.which", side_effect=lambda c: f"{c}.exe" if c == "claude" else None), mock.patch(
                "hub.providers._windows_local_programs", return_value=root / "NoProg"
            ):
                provs = detect_all_providers()
                self.assertTrue(any(p["provider_id"] == "claude" and p["installed"] for p in provs))
                claude = get_provider("claude")
                res = claude.launch(
                    Path(d1["draft_dir"]),
                    brief_text="Double speed",
                    draft_meta=d1,
                    module_client=mgr.get_client("palim-mock"),
                    dry_run=True,
                )
            self.assertTrue(res["dry_run"])
            self.assertTrue((Path(d1["draft_dir"]) / BRIEF_FILENAME).is_file())
            mcp_cfg_path = Path(d1["draft_dir"]) / ".mcp.json"
            self.assertTrue(mcp_cfg_path.is_file())
            self.assertTrue((Path(d1["draft_dir"]) / ".vscode" / "mcp.json").is_file())
            mcp_cfg = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
            srv_args = mcp_cfg["mcpServers"]["palim-devmcp"]["args"]
            self.assertIn("mcp", srv_args)
            self.assertIn(d1["draft_id"], srv_args)

            del_res = delete_draft(d1["draft_id"], manager=mgr, restore_saves=True, drafts_root=hub_root / "drafts")
            self.assertTrue(del_res["deleted"])
            self.assertTrue(del_res["restored_saves"]["restored"])
            self.assertFalse(Path(d1["sandbox_dir"]).exists())

            # Rollback removes draft & sandbox when init fails
            fail_mod = _write_mock_engine_module(root / "FailMod", fail_on_init=True)
            mgr.set_dev_override(fail_mod)
            sb_fail_root = root / "SandboxesFail"
            with self.assertRaises(RuntimeError):
                create_draft(game_dir, manager=mgr, sandbox_root=sb_fail_root, save_mode="none")
            self.assertEqual(list(sb_fail_root.iterdir()) if sb_fail_root.exists() else [], [])

            # Draft ID traversal guards and provider negative errors
            for bad_id in ("", ".", "..", "../evil", "..\\evil", "a:b", "sub/id"):
                with self.assertRaises(ValueError, msg=bad_id):
                    get_draft(bad_id, drafts_root=hub_root / "drafts")
                with self.assertRaises(ValueError, msg=bad_id):
                    delete_draft(bad_id, manager=mgr, drafts_root=hub_root / "drafts")

            with self.assertRaises(KeyError):
                get_provider("nonexistent_provider")

            with mock.patch("hub.providers.shutil.which", return_value=None), mock.patch(
                "hub.providers._windows_local_programs", return_value=root / "NoProg"
            ):
                with self.assertRaises(FileNotFoundError):
                    get_provider("claude").launch(
                        Path(d2["draft_dir"]),
                        brief_text="test",
                        draft_meta=d2,
                        module_client=mgr.get_client("palim-mock"),
                        dry_run=True,
                    )


if __name__ == "__main__":
    unittest.main()
