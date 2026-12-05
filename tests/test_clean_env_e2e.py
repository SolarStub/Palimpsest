#!/usr/bin/env python3
"""Product E2E tests for Palimpsest catalog install, compatibility, and providers."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from hub.module_manager import ModuleManager
from hub.ui.api import PalimUiApi


class _FakeHttpResp(io.BytesIO):
    def __enter__(self) -> "_FakeHttpResp":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _create_mock_unity_game(game_dir: Path) -> None:
    game_dir.mkdir(parents=True, exist_ok=True)
    (game_dir / "TestGame.exe").write_bytes(b"MZ" + b"\x00" * 128)
    (game_dir / "UnityPlayer.dll").write_bytes(b"MZ" + b"\x00" * 64)
    managed = game_dir / "TestGame_Data" / "Managed"
    managed.mkdir(parents=True, exist_ok=True)
    (managed / "Assembly-CSharp.dll").write_bytes(b"MZ" + b"\x00" * 64)
    (game_dir / "TestGame_Data" / "globalgamemanagers").write_bytes(b"2022.3.10f1\x00")


def _build_minimal_module_zip(dest_zip: Path, *, version: str = "0.2.0") -> str:
    manifest = {
        "id": "palim-unity",
        "name": "Palim: Unity",
        "description": "Test module",
        "version": version,
        "contractVersion": "1.0",
        "minHubVersion": "0.1.0",
        "engine": "unity",
        "toolPrefix": "unity_",
        "entrypoint": {"runtime": "python", "script": "cli/mod.py", "module": "cli.mod"},
        "commands": ["version", "detect", "doctor", "prereqs", "sandbox", "saves", "init", "export", "sync"],
        "detectSignatures": {"anyFiles": ["UnityPlayer.dll"], "anyDirs": ["*_Data/Managed"]},
        "supportedRuntimes": ["unity-mono-bepinex5"],
        "devmcp": {
            "defaultPort": 27015,
            "portRange": [27015, 27099],
            "protocolVersion": "2024-11-05",
            "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
            "toolsManifest": "tools_manifest.json",
            "supportsAuthToken": True,
        },
        "requirements": {"pythonMin": "3.10", "dotnetSdkMin": "8.0"},
        "update": {"provider": "github", "repo": "SolarStub/palim-unity", "assetPrefix": "palim-unity-"},
    }
    cli_py = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "cmd = sys.argv[1]\n"
        "if cmd == 'version':\n"
        f"    print(json.dumps({{'ok': True, 'id': 'palim-unity', 'version': '{version}'}}))\n"
        "elif cmd == 'doctor':\n"
        "    print(json.dumps({'ok': True, 'checks': []}))\n"
        "elif cmd == 'prereqs':\n"
        "    print(json.dumps({'ok': True, 'dotnet_sdk': {'installed': True, 'meets_requirement': True, 'version': '8.0.100'}}))\n"
        "elif cmd == 'detect':\n"
        "    gd = sys.argv[sys.argv.index('--game-dir') + 1]\n"
        "    print(json.dumps({'ok': True, 'supported': True, 'engine': 'unity', 'runtime': 'mono', 'arch': 'x64', 'unity_version': '2022.3.10f1', 'game_name': Path(gd).name, 'game_dir': gd}))\n"
        "elif cmd == 'sandbox':\n"
        "    sub = sys.argv[2]\n"
        "    if sub == 'estimate':\n"
        "        sb = sys.argv[sys.argv.index('--sandbox-dir') + 1] if '--sandbox-dir' in sys.argv else str(Path(sys.argv[sys.argv.index('--game-dir') + 1]).parent / 'Sandbox')\n"
        "        print(json.dumps({'ok': True, 'sandbox_dir': sb, 'game_size_bytes': 1024, 'effective_mode': 'copy', 'estimated_disk_bytes': 1024, 'free_bytes': 10000000, 'enough_space': True}))\n"
        "    elif sub == 'status':\n"
        "        print(json.dumps({'ok': True, 'running_processes': []}))\n"
        "    elif sub == 'remove':\n"
        "        print(json.dumps({'ok': True, 'removed': True}))\n"
        "    else:\n"
        "        print(json.dumps({'ok': True}))\n"
        "elif cmd == 'saves':\n"
        "    sub = sys.argv[2]\n"
        "    if sub == 'status':\n"
        "        print(json.dumps({'ok': True, 'candidates': [], 'has_backup': False}))\n"
        "    else:\n"
        "        print(json.dumps({'ok': True}))\n"
        "elif cmd == 'init':\n"
        "    ws = Path(sys.argv[sys.argv.index('--target') + 1])\n"
        "    gd = Path(sys.argv[sys.argv.index('--game-dir') + 1])\n"
        "    ws.mkdir(parents=True, exist_ok=True)\n"
        "    gd.mkdir(parents=True, exist_ok=True)\n"
        "    (ws / 'palim.profile.yaml').write_text('game: test\\n', encoding='utf-8')\n"
        "    print(json.dumps({'ok': True, 'workspace': str(ws), 'sandbox_dir': str(gd), 'game_name': gd.name}))\n"
        "else:\n"
        "    print(json.dumps({'ok': True}))\n"
    )
    tools_manifest = {"core": [{"name": "get_scene_tree", "description": "Scene tree"}], "extensions": []}

    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("palim-unity/palim-module.json", json.dumps(manifest, indent=2))
        zf.writestr("palim-unity/cli/mod.py", cli_py)
        zf.writestr("palim-unity/tools_manifest.json", json.dumps(tools_manifest))

    return hashlib.sha256(dest_zip.read_bytes()).hexdigest()


class CleanEnvE2ETests(unittest.TestCase):
    def test_api_catalog_install_and_dotnet_fallback_without_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean_hub = root / "hub_data"
            mod_zip = root / "palim-unity-0.2.0.zip"
            mod_sha = _build_minimal_module_zip(mod_zip, version="0.2.0")
            release_payload = {
                "tag_name": "v0.2.0",
                "html_url": "https://github.com/SolarStub/palim-unity/releases/tag/v0.2.0",
                "assets": [
                    {
                        "name": "palim-unity-0.2.0.zip",
                        "browser_download_url": "https://example.invalid/palim-unity-0.2.0.zip",
                        "digest": f"sha256:{mod_sha}",
                    }
                ],
            }

            def _fake_opener(req: object, timeout: float = 15.0) -> _FakeHttpResp:
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if "releases/latest" in url:
                    return _FakeHttpResp(json.dumps(release_payload).encode("utf-8"))
                if url.endswith("palim-unity-0.2.0.zip"):
                    return _FakeHttpResp(mod_zip.read_bytes())
                raise AssertionError(f"Unexpected URL: {url}")

            api = PalimUiApi(hub_root=clean_hub, drafts_root=clean_hub / "drafts", auto_discover_siblings=False)
            sdk_res = api.check_dotnet()
            self.assertTrue(sdk_res["ok"])
            self.assertIn("dotnet", sdk_res)

            with patch("hub.module_manager.urllib.request.urlopen", side_effect=_fake_opener):
                inst = api.install_module_from_catalog("palim-unity")
            self.assertTrue(inst["ok"])
            self.assertEqual(inst["id"], "palim-unity")
            self.assertTrue(inst["compatibility"]["ok"])
            self.assertTrue(inst["catalog"][0]["installed"])

            bad_prov = api.set_default_provider("nonexistent-provider")
            self.assertFalse(bad_prov["ok"])

            set_prov = api.set_default_provider("agy")
            self.assertEqual(set_prov["default_provider_id"], "agy")
            clr_prov = api.set_default_provider(None)
            self.assertTrue(clr_prov["ok"])
            self.assertIsNone(clr_prov["default_provider_id"])
            self.assertIsNone(api.get_initial_state()["default_provider_id"])

    def test_compatibility_handles_needs_setup_doctor_and_real_module(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mod_dir = root / "mod_needs_setup"
            (mod_dir / "cli").mkdir(parents=True)
            manifest = {
                "id": "palim-unity",
                "name": "Palim: Unity",
                "description": "Test",
                "version": "0.1.0",
                "contractVersion": "1.0",
                "minHubVersion": "0.1.0",
                "engine": "unity",
                "toolPrefix": "unity_",
                "entrypoint": {"runtime": "python", "script": "cli/mod.py", "module": "cli.mod"},
                "commands": ["version", "doctor", "prereqs"],
                "supportedRuntimes": ["unity-mono-bepinex5"],
                "devmcp": {
                    "defaultPort": 27015,
                    "portRange": [27015, 27099],
                    "protocolVersion": "2024-11-05",
                    "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
                    "toolsManifest": "tools_manifest.json",
                },
                "requirements": {"pythonMin": "3.10", "dotnetSdkMin": "8.0"},
            }
            (mod_dir / "palim-module.json").write_text(json.dumps(manifest), encoding="utf-8")
            (mod_dir / "tools_manifest.json").write_text(json.dumps({"core": [], "extensions": []}), encoding="utf-8")
            (mod_dir / "cli" / "mod.py").write_text(
                "import json, sys\n"
                "if sys.argv[1] == 'doctor':\n"
                "    print(json.dumps({'ok': True, 'verdict': 'NEEDS_SETUP', 'exit_code': 1, 'checks': ["
                "{'name': 'python', 'status': 'ok'}, {'name': 'dotnet_sdk', 'status': 'ok'}, {'name': 'target_input', 'status': 'fail'}]}))\n"
                "    raise SystemExit(1)\n"
                "elif sys.argv[1] == 'prereqs':\n"
                "    print(json.dumps({'ok': True, 'dotnet_sdk': {'installed': True, 'meets_requirement': True, 'version': '8.0.100'}}))\n",
                encoding="utf-8",
            )
            api = PalimUiApi(hub_root=root / "hub", module_root=mod_dir, auto_discover_siblings=False)
            rep = api.get_compatibility_report(run_doctor=True)
            self.assertTrue(rep["ok"])
            self.assertTrue(rep["compatibility"]["ok"])
            self.assertTrue(rep["compatibility"]["modules"][0]["doctor_ok"])
            self.assertTrue(rep["compatibility"]["modules"][0]["dotnet_ok"])

            # Now test failing dotnet_sdk check & FAIL verdict
            (mod_dir / "cli" / "mod.py").write_text(
                "import json, sys\n"
                "if sys.argv[1] == 'doctor':\n"
                "    print(json.dumps({'ok': True, 'verdict': 'FAIL', 'exit_code': 2, 'checks': ["
                "{'name': 'dotnet_sdk', 'status': 'fail'}]}))\n"
                "    raise SystemExit(2)\n"
                "elif sys.argv[1] == 'prereqs':\n"
                "    print(json.dumps({'ok': True, 'dotnet_sdk': {'installed': False, 'meets_requirement': False, 'version': None}}))\n",
                encoding="utf-8",
            )
            rep_fail = api.get_compatibility_report(run_doctor=True)
            self.assertTrue(rep_fail["ok"])
            self.assertFalse(rep_fail["compatibility"]["ok"])
            self.assertFalse(rep_fail["compatibility"]["modules"][0]["dotnet_ok"])

            # If sibling palim-unity exists in workspace, verify live doctor compatibility against it too
            real_unity = Path(__file__).resolve().parents[2] / "palim-unity"
            if (real_unity / "palim-module.json").is_file():
                real_api = PalimUiApi(hub_root=root / "hub_real", module_root=real_unity, auto_discover_siblings=False)
                real_rep = real_api.get_compatibility_report(run_doctor=True)
                self.assertTrue(real_rep["ok"])
                self.assertTrue(real_rep["compatibility"]["modules"][0]["doctor_ok"])

    def test_release_install_negative_and_security_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mgr = ModuleManager(hub_root=root / "hub", auto_discover_siblings=False)

            with self.assertRaises(ValueError):
                mgr.install_module_from_release("palim-unity", repo="owner/repo?x=1")
            with self.assertRaises(ValueError):
                mgr.install_module_from_release("palim-unity", release_data=["not-a-dict"])  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                mgr.install_module_from_release("palim-unity", release_data={"tag_name": "invalid", "assets": []})
            with self.assertRaises(ValueError):
                mgr.install_module_from_release("palim-unity", release_data={"tag_name": "v1.0.0", "assets": []})
            with self.assertRaises(ValueError):
                mgr.install_module_from_release(
                    "palim-unity",
                    release_data={
                        "tag_name": "v1.0.0",
                        "assets": [{"name": "../../evil.zip", "browser_download_url": "https://example.invalid/a.zip"}],
                    },
                )
            with self.assertRaises(ValueError):
                mgr.install_module_from_release(
                    "palim-unity",
                    release_data={
                        "tag_name": "v1.0.0",
                        "assets": [{"name": "palim-unity-1.0.0.zip", "browser_download_url": "http://insecure.invalid/a.zip"}],
                    },
                )

            # URLError on metadata fetch
            with patch("hub.module_manager.urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
                with self.assertRaises(RuntimeError):
                    mgr.install_module_from_release("palim-unity")

            # Empty .sha256 & sha256_url network failure & hash mismatch
            mod_zip = root / "palim-unity-1.0.0.zip"
            _build_minimal_module_zip(mod_zip, version="1.0.0")
            rel_with_sha_url = {
                "tag_name": "v1.0.0",
                "assets": [
                    {"name": "palim-unity-1.0.0.zip", "browser_download_url": "https://example.invalid/m.zip"},
                    {"name": "palim-unity-1.0.0.zip.sha256", "browser_download_url": "https://example.invalid/m.zip.sha256"},
                ],
            }
            with patch(
                "hub.module_manager.urllib.request.urlopen",
                side_effect=lambda req, timeout=15.0: _FakeHttpResp(b"   \n"),
            ):
                with self.assertRaises(ValueError):
                    mgr.install_module_from_release("palim-unity", release_data=rel_with_sha_url)

            with patch(
                "hub.module_manager.urllib.request.urlopen",
                side_effect=urllib.error.URLError("sha timeout"),
            ):
                with self.assertRaises(RuntimeError):
                    mgr.install_module_from_release("palim-unity", release_data=rel_with_sha_url)

            rel_bad_hash = {
                "tag_name": "v1.0.0",
                "assets": [
                    {
                        "name": "palim-unity-1.0.0.zip",
                        "browser_download_url": "https://example.invalid/m.zip",
                        "digest": "sha256:" + ("0" * 64),
                    }
                ],
            }
            with patch(
                "hub.module_manager.urllib.request.urlopen",
                side_effect=lambda req, timeout=15.0: _FakeHttpResp(mod_zip.read_bytes()),
            ):
                with self.assertRaises(ValueError):
                    mgr.install_module_from_release("palim-unity", release_data=rel_bad_hash)

    def test_hub_dotnet_sdk_check_and_install_edge_cases(self) -> None:
        with patch("hub.ui.api.shutil.which", return_value=None):
            res_missing = PalimUiApi._hub_check_dotnet_sdk()
            self.assertFalse(res_missing["installed"])
            self.assertFalse(res_missing["meets_requirement"])

        fake_proc_err = MagicMock(returncode=1, stdout="No SDKs were found.\n")
        with patch("hub.ui.api.shutil.which", return_value="dotnet"), patch(
            "hub.ui.api.subprocess.run", return_value=fake_proc_err
        ):
            res_err = PalimUiApi._hub_check_dotnet_sdk()
            self.assertFalse(res_err["installed"])
            self.assertIsNone(res_err["version"])

        fake_proc_6 = MagicMock(returncode=0, stdout="6.0.400 [" + "C:" + "\\Program Files\\dotnet\\sdk]\n")
        with patch("hub.ui.api.shutil.which", return_value="dotnet"), patch(
            "hub.ui.api.subprocess.run", return_value=fake_proc_6
        ):
            res_6 = PalimUiApi._hub_check_dotnet_sdk()
            self.assertTrue(res_6["installed"])
            self.assertFalse(res_6["meets_requirement"])
            self.assertEqual(res_6["version"], "6.0.400")

        fake_proc_8 = MagicMock(returncode=0, stdout="8.0.404 [" + "C:" + "\\Program Files\\dotnet\\sdk]\n")
        with patch("hub.ui.api.shutil.which", return_value="dotnet"), patch(
            "hub.ui.api.subprocess.run", return_value=fake_proc_8
        ):
            res_8 = PalimUiApi._hub_check_dotnet_sdk()
            self.assertTrue(res_8["installed"])
            self.assertTrue(res_8["meets_requirement"])
            self.assertEqual(res_8["version"], "8.0.404")

        with patch("hub.ui.api.os.name", "nt"), patch("hub.ui.api.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError):
                PalimUiApi._hub_install_dotnet_sdk()


if __name__ == "__main__":
    unittest.main()
