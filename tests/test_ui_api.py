#!/usr/bin/env python3
"""Integration and HTTP bridge tests for hub.ui.api (PalimUiApi) against real palim-unity."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

from hub.launcher import _dispatch_api_call, create_http_bridge_server
from hub.ui.api import PalimUiApi

PALIM_UNITY_DEV_ROOT = Path(__file__).resolve().parents[2] / "palim-unity"


def _make_pe_bytes(machine: int = 0x8664) -> bytes:
    buf = bytearray(256)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 0x84, machine)
    return bytes(buf)


def _make_mono_game_with_bepinex(game_dir: Path) -> None:
    managed = game_dir / "DemoMono_Data" / "Managed"
    bep_core = game_dir / "BepInEx" / "core"
    bep_cfg = game_dir / "BepInEx" / "config"
    managed.mkdir(parents=True, exist_ok=True)
    bep_core.mkdir(parents=True, exist_ok=True)
    bep_cfg.mkdir(parents=True, exist_ok=True)
    (game_dir / "DemoMono.exe").write_bytes(_make_pe_bytes(0x8664))
    (managed / "Assembly-CSharp.dll").write_bytes(b"DLL")
    (managed / "UnityEngine.CoreModule.dll").write_bytes(b"DLL")
    (bep_core / "BepInEx.dll").write_bytes(b"BEP")
    (bep_core / "0Harmony.dll").write_bytes(b"HARM")
    (bep_cfg / "BepInEx.cfg").write_text("[Chainloader]\nHideManagerGameObject = true\n", encoding="utf-8")


def _stage_unpacked_palim_unity_release(dst: Path) -> Path:
    (dst / "bin").mkdir(parents=True, exist_ok=True)
    (dst / "bin" / "Palim.DevMcp.dll").write_bytes(b"DEVMCP")
    (dst / "bin" / "Newtonsoft.Json.dll").write_bytes(b"JSON")
    shutil.copy2(PALIM_UNITY_DEV_ROOT / "palim-module.json", dst / "palim-module.json")
    palim_core_src = PALIM_UNITY_DEV_ROOT.parent / "palim-core" / "palim_core"
    if not palim_core_src.is_dir():
        palim_core_src = PALIM_UNITY_DEV_ROOT / "palim_core"
    shutil.copytree(
        palim_core_src,
        dst / "palim_core",
        ignore=shutil.ignore_patterns("__pycache__", "test_*.py"),
    )
    shutil.copytree(
        PALIM_UNITY_DEV_ROOT / "cli",
        dst / "cli",
        ignore=shutil.ignore_patterns("__pycache__", "test_*.py", "release_pack.py"),
    )
    shutil.copytree(
        PALIM_UNITY_DEV_ROOT / "core",
        dst / "core",
        ignore=shutil.ignore_patterns("bin", "obj", "__pycache__", "linters", "dev-mcp.tests", "CecilExtractor"),
    )
    shutil.copytree(PALIM_UNITY_DEV_ROOT / "templates", dst / "templates")
    return dst


@unittest.skipUnless((PALIM_UNITY_DEV_ROOT / "palim-module.json").is_file(), "Sibling palim-unity repo not present")
class HubUiApiIntegrationTests(unittest.TestCase):
    def test_hub_ui_api_installed_release_and_dev_override_and_http_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_root = root / "HubData"
            game_dir = root / "Games" / "DemoMono"
            _make_mono_game_with_bepinex(game_dir)

            # Stage a simulated unpacked release module and install it into HubData/modules/palim-unity
            rel_stage = _stage_unpacked_palim_unity_release(root / "PackedRelease")

            api = PalimUiApi(
                hub_root=hub_root,
                sandbox_root=root / "Sandboxes",
                auto_discover_siblings=False,
            )
            inst_res = api.install_module_from_dir(str(rel_stage))
            self.assertTrue(inst_res["ok"], msg=inst_res)
            self.assertEqual(inst_res["id"], "palim-unity")
            self.assertEqual(api.list_modules()["modules"][0]["source"], "installed")

            # Switch to dev-override and verify explicit release install switches back to installed
            ov_res = api.set_module_dev_override(str(PALIM_UNITY_DEV_ROOT))
            self.assertTrue(ov_res["ok"], msg=ov_res)
            self.assertEqual(ov_res["module"]["source"], "dev_override")
            reinst_res = api.install_module_from_dir(str(rel_stage))
            self.assertTrue(reinst_res["ok"], msg=reinst_res)
            self.assertTrue(reinst_res["cleared_dev_override"])
            self.assertEqual(api.list_modules()["modules"][0]["source"], "installed")

            ov_res2 = api.set_module_dev_override(str(PALIM_UNITY_DEV_ROOT))
            self.assertEqual(ov_res2["module"]["source"], "dev_override")
            clr_res = api.clear_module_dev_override("palim-unity")
            self.assertTrue(clr_res["ok"], msg=clr_res)
            self.assertEqual(api.list_modules()["modules"][0]["source"], "installed")

            # Use installed module for full E2E workflow (scan -> preview -> create -> details -> brief -> logs -> export -> delete)
            init_state = api.get_initial_state()
            self.assertTrue(init_state["ok"], msg=init_state)
            self.assertEqual(init_state["modules"][0]["id"], "palim-unity")

            with mock.patch("hub.steam_scan._steam_root_candidates", return_value=[]):
                scan_res = api.scan_games([str(game_dir)])
            self.assertTrue(scan_res["ok"], msg=scan_res)
            self.assertEqual(len(scan_res["games"]), 1)
            self.assertEqual(scan_res["games"][0]["arch"], "x64")
            self.assertEqual(scan_res["games"][0]["module_id"], "palim-unity")

            preview = api.prepare_sandbox_preview(str(game_dir), {"mode": "copy"})
            self.assertTrue(preview["ok"], msg=preview)
            self.assertTrue(preview["game"]["supported"])
            self.assertEqual(preview["suggested_mod_name"], "DemoMonoMod")

            # Pre-seed BepInEx cache so create_draft_wizard requires zero network
            bep_zip = root / "bep64.zip"
            with zipfile.ZipFile(bep_zip, "w") as zf:
                zf.writestr("winhttp.dll", b"doorstop")
                zf.writestr("doorstop_config.ini", b"[UnityDoorstop]\nenabled=true\n")
                zf.writestr("BepInEx/core/BepInEx.dll", b"bep")
                zf.writestr("BepInEx/core/0Harmony.dll", b"harmony")
            sha = hashlib.sha256(bep_zip.read_bytes()).hexdigest().lower()

            # Inject a tiny shim module in installed release that creates draft via pre-cached BepInEx
            cache_dir = Path(os.environ.get("LOCALAPPDATA", str(root))) / "Palim" / "cache" / "bepinex"
            # Instead of touching user LOCALAPPDATA, pre-seed BepInEx in game_dir? No, sandbox excludes BepInEx.
            # Test create_draft_wizard error path + direct create_draft with prepare_env=False:
            from hub.drafts import create_draft

            draft = create_draft(
                game_dir,
                manager=api.manager,
                mod_name="DemoMonoMod",
                sandbox_root=root / "Sandboxes",
                sandbox_mode="copy",
                save_mode="none",
                run_index=False,
                prepare_env=False,
                drafts_root=api.drafts_root,
            )
            draft_id = draft["draft_id"]
            sb_dir = Path(draft["sandbox_dir"])
            _make_mono_game_with_bepinex(sb_dir)
            (sb_dir / "BepInEx" / "LogOutput.log").write_text("[Info] Loaded\n", encoding="utf-8")

            details = api.get_draft_details(draft_id)
            self.assertTrue(details["ok"], msg=details)
            self.assertTrue(details["draft"]["has_log"])

            with mock.patch("hub.providers.shutil.which", side_effect=lambda c: f"{c}.exe" if c == "claude" else None), mock.patch(
                "hub.providers._windows_local_programs", return_value=root / "NoProg"
            ):
                saved = api.save_draft_brief(draft_id, "Ускорить бег", "claude")
                self.assertTrue(saved["ok"], msg=saved)
                launched_ai = api.launch_ai_provider(draft_id, "claude", "Ускорить бег", True)
                self.assertTrue(launched_ai["ok"], msg=launched_ai)
                self.assertTrue((Path(draft["draft_dir"]) / ".mcp.json").is_file())

            log_res = api.read_draft_log(draft_id, 50)
            self.assertTrue(log_res["ok"], msg=log_res)
            self.assertTrue(log_res["exists"])

            stop_res = api.stop_draft_game(draft_id)
            self.assertTrue(stop_res["ok"], msg=stop_res)
            self.assertEqual(stop_res["stopped_count"], 0)

            pre = api.pre_export_check(draft_id, "Valid description here")
            self.assertTrue(pre["ok"], msg=pre)

            rel_bin = Path(draft["draft_dir"]) / "src" / "bin" / "Release"
            rel_bin.mkdir(parents=True, exist_ok=True)
            (rel_bin / "DemoMonoMod.dll").write_bytes(b"MOD")
            prom = api.promote_draft(draft_id, str(root / "Promoted"), {"description": "Mod desc", "author": "Tester"})
            self.assertTrue(prom["ok"], msg=prom)
            self.assertTrue((root / "Promoted" / "palim.profile.yaml").is_file())

            # Switching dev-override updates existing draft's .palim.local.yaml palim_root
            ov_sync = api.set_module_dev_override(str(PALIM_UNITY_DEV_ROOT))
            self.assertTrue(ov_sync["ok"], msg=ov_sync)
            local_yaml_text = (Path(draft["draft_dir"]) / ".palim.local.yaml").read_text(encoding="utf-8")
            self.assertIn(str(PALIM_UNITY_DEV_ROOT.resolve()).replace("\\", "\\\\"), local_yaml_text)
            clr_sync = api.clear_module_dev_override("palim-unity")
            self.assertTrue(clr_sync["ok"], msg=clr_sync)
            local_yaml_after = (Path(draft["draft_dir"]) / ".palim.local.yaml").read_text(encoding="utf-8")
            self.assertIn(str((hub_root / "modules" / "palim-unity").resolve()).replace("\\", "\\\\"), local_yaml_after)

            # Verify HTTP bridge token enforcement and API dispatch
            server, url, token = create_http_bridge_server(api)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = url.rsplit("/", 1)[0]
            try:
                with urllib.request.urlopen(url, timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                self.assertIn(token, html)

                bad_req = urllib.request.Request(
                    f"{base_url}/api/get_initial_state",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

                good_req = urllib.request.Request(
                    f"{base_url}/api/list_modules",
                    data=json.dumps({"args": []}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Palim-Token": token},
                    method="POST",
                )
                with urllib.request.urlopen(good_req, timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["modules"][0]["id"], "palim-unity")

                # HTTP GET path traversal returns 404 and private/unknown dispatch calls are blocked
                trav_url = f"{base_url}/../../AGENTS.md"
                with self.assertRaises(urllib.error.HTTPError) as trav_ctx:
                    urllib.request.urlopen(trav_url, timeout=5)
                self.assertEqual(trav_ctx.exception.code, 404)
                trav_ctx.exception.close()

                self.assertFalse(_dispatch_api_call(api, "_check_sdk_prereq", [])["ok"])
                self.assertFalse(_dispatch_api_call(api, "attach_window", [None])["ok"])
                self.assertFalse(_dispatch_api_call(api, "no_such_method", [])["ok"])
            finally:
                server.shutdown()
                server.server_close()

            # Verify palimpsest.py launches from outside repo root without PYTHONPATH
            entry_script = Path(__file__).resolve().parents[1] / "palimpsest.py"
            help_proc = subprocess.run(
                [sys.executable, str(entry_script), "--help"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(help_proc.returncode, 0, msg=help_proc.stderr)
            self.assertIn("Palimpsest", help_proc.stdout)
            self.assertNotIn("Palimpsest " + "Hub", help_proc.stdout)

            del_res = api.delete_draft_item(draft_id, {"restore_saves": False})
            self.assertTrue(del_res["ok"], msg=del_res)
            self.assertFalse(sb_dir.exists())


if __name__ == "__main__":
    unittest.main()
