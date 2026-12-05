#!/usr/bin/env python3
"""Unit tests for hub.module_client and hub.module_manager."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from hub import HUB_VERSION
from hub.module_client import MANIFEST_FILENAME, ModuleCliClient, ModuleContractError, validate_module_manifest
from hub.module_manager import ModuleManager


def _write_dummy_module(root: Path, *, mod_id: str = "palim-dummy", version: str = "0.1.0", min_hub: str = "0.1.0") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    ep = root / "entry.py"
    ep.write_text(
        "import json, sys\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else 'version'\n"
        f"print(json.dumps({{'ok': True, 'command': cmd, 'id': '{mod_id}', 'version': '{version}'}}))\n",
        encoding="utf-8",
    )
    manifest = {
        "id": mod_id,
        "name": f"Dummy {mod_id}",
        "version": version,
        "contractVersion": "1.0",
        "minHubVersion": min_hub,
        "engine": "dummy",
        "toolPrefix": "dummy_",
        "entrypoint": {"runtime": "python", "script": "entry.py"},
        "commands": ["version", "detect"],
        "detectSignatures": {"anyFiles": ["Dummy.exe"]},
        "supportedRuntimes": ["dummy-v1"],
        "devmcp": {
            "defaultPort": 27015,
            "portRange": [27015, 27099],
            "protocolVersion": "2024-11-05",
            "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
            "toolsManifest": "tools_manifest.json",
        },
    }
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


class ModuleManagerTests(unittest.TestCase):
    def test_manifest_validation_rejects_bad_contracts_and_future_hub(self) -> None:
        self.assertTrue(validate_module_manifest("not-a-dict"))
        self.assertTrue(validate_module_manifest({"id": "palim-x"}))

        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = _write_dummy_module(Path(tmp) / "FutureMod", min_hub="9.9.9")
            with self.assertRaises(ValueError):
                ModuleCliClient(mod_dir)

            bad_contract = json.loads((mod_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
            bad_contract["minHubVersion"] = HUB_VERSION
            bad_contract["contractVersion"] = "2.0"
            errs = validate_module_manifest(bad_contract)
            self.assertTrue(any("contractVersion" in e for e in errs))

            bad_bounds = json.loads((mod_dir / MANIFEST_FILENAME).read_text(encoding="utf-8"))
            bad_bounds["minHubVersion"] = HUB_VERSION
            bad_bounds["name"] = "   "
            bad_bounds["engine"] = ""
            bad_bounds["entrypoint"] = {"runtime": "python", "script": "   "}
            bad_bounds["devmcp"] = {
                **bad_bounds["devmcp"],
                "portRange": [-5, 999999],
                "canonicalTools": [],
            }
            bound_errs = "\n".join(validate_module_manifest(bad_bounds))
            self.assertIn("name", bound_errs)
            self.assertIn("engine", bound_errs)
            self.assertIn("entrypoint", bound_errs)
            self.assertIn("portRange", bound_errs)
            self.assertIn("canonicalTools", bound_errs)

            # Traversal in entrypoint.script must be rejected at registration/install and execution
            outside_script = Path(tmp) / "outside.py"
            outside_script.write_text("print('evil')\n", encoding="utf-8")
            esc_mod = _write_dummy_module(Path(tmp) / "EscMod", mod_id="palim-esc")
            esc_manifest = json.loads((esc_mod / MANIFEST_FILENAME).read_text(encoding="utf-8"))
            esc_manifest["entrypoint"]["script"] = "../outside.py"
            (esc_mod / MANIFEST_FILENAME).write_text(json.dumps(esc_manifest), encoding="utf-8")
            mgr = ModuleManager(hub_root=Path(tmp) / "HubEsc", auto_discover_siblings=False)
            with self.assertRaises(ValueError):
                mgr.set_dev_override(esc_mod)
            with self.assertRaises(ValueError):
                mgr.install_module_from_dir(esc_mod)
            with self.assertRaises(FileNotFoundError):
                ModuleCliClient(esc_mod)._base_command()

    def test_install_dev_override_and_env_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_root = root / "HubData"
            rel_mod = _write_dummy_module(root / "ReleaseMod", mod_id="palim-unity", version="0.1.0")
            dev_mod = _write_dummy_module(root / "DevMod", mod_id="palim-unity", version="0.2.0-dev")
            env_mod = _write_dummy_module(root / "EnvMod", mod_id="palim-unity", version="0.3.0-env")

            mgr = ModuleManager(hub_root=hub_root, auto_discover_siblings=False)
            self.assertEqual(mgr.list_modules(), [])
            with self.assertRaises(FileNotFoundError):
                mgr.get_client()

            inst = mgr.install_module_from_dir(rel_mod)
            self.assertTrue(inst["installed"])
            with self.assertRaises(FileExistsError):
                mgr.install_module_from_dir(rel_mod, overwrite=False)
            self.assertEqual(mgr.get_client("palim-unity").version()["version"], "0.1.0")

            mgr.set_dev_override(dev_mod)
            entry = mgr.list_module_entry("palim-unity")
            self.assertEqual(entry["source"], "dev_override")
            self.assertEqual(mgr.get_client("palim-unity").version()["version"], "0.2.0-dev")

            with mock.patch.dict(os.environ, {"PALIM_MODULE_DIR": str(env_mod)}):
                self.assertEqual(mgr.list_module_entry("palim-unity")["source"], "env")
                self.assertEqual(mgr.get_client("palim-unity").version()["version"], "0.3.0-env")

            cleared = mgr.clear_dev_override("palim-unity")
            self.assertTrue(cleared["cleared"])
            self.assertEqual(mgr.list_module_entry("palim-unity")["source"], "installed")
            self.assertEqual(mgr.get_client("palim-unity").version()["version"], "0.1.0")

    def test_module_cli_client_rejects_malformed_json_and_unlisted_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mod_dir = _write_dummy_module(Path(tmp) / "Dummy")
            client = ModuleCliClient(mod_dir)
            with self.assertRaises(ValueError):
                client.run_json("build")

            with mock.patch("hub.module_client.subprocess.run") as m_run:
                m_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="not json", stderr="")
                with self.assertRaises(ModuleContractError):
                    client.version()
                m_run.return_value = subprocess.CompletedProcess(
                    args=[],
                    returncode=1,
                    stdout='{"ok": false, "code": "BOOM", "error": "failed"}',
                    stderr="",
                )
                with self.assertRaises(ModuleContractError) as ctx:
                    client.version()
                self.assertEqual(ctx.exception.code, "BOOM")

    def test_archive_install_zipslip_sha256_running_lock_and_release_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub_root = root / "HubUpd"
            drafts_root = hub_root / "drafts"
            mgr = ModuleManager(hub_root=hub_root, auto_discover_siblings=False)

            def _make_updatable_mod(base: Path, version: str, *, running_pid: int | None = None) -> Path:
                base.mkdir(parents=True, exist_ok=True)
                (base / "entry.py").write_text(
                    "import json, sys\n"
                    "from pathlib import Path\n"
                    "argv = sys.argv[1:]\n"
                    "cmd = argv[0]\n"
                    "if cmd == 'version':\n"
                    f"    print(json.dumps({{'ok': True, 'command': 'version', 'id': 'palim-dummy', 'version': '{version}'}}))\n"
                    "elif cmd == 'sandbox' and argv[1] == 'status':\n"
                    f"    procs = [{{'name': 'Game.exe', 'pid': {running_pid}}}] if {running_pid is not None} else []\n"
                    "    print(json.dumps({'ok': True, 'command': 'sandbox', 'action': 'status', 'running_processes': procs}))\n"
                    "elif cmd == 'sync':\n"
                    "    ws = Path(argv[argv.index('--workspace') + 1])\n"
                    f"    (ws / 'synced_ver.txt').write_text('{version}', encoding='utf-8')\n"
                    "    print(json.dumps({'ok': True, 'command': 'sync', 'devmcp_updated': True}))\n",
                    encoding="utf-8",
                )
                manifest = {
                    "id": "palim-dummy",
                    "name": "Dummy palim-dummy",
                    "version": version,
                    "contractVersion": "1.0",
                    "minHubVersion": "0.1.0",
                    "engine": "dummy",
                    "toolPrefix": "dummy_",
                    "entrypoint": {"runtime": "python", "script": "entry.py"},
                    "commands": ["version", "detect", "sandbox", "sync"],
                    "supportedRuntimes": ["dummy-v1"],
                    "devmcp": {
                        "defaultPort": 27015,
                        "portRange": [27015, 27099],
                        "protocolVersion": "2024-11-05",
                        "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
                        "toolsManifest": "tools_manifest.json",
                    },
                    "update": {
                        "provider": "github",
                        "repo": "potato2236/palim-dummy",
                        "assetPrefix": "palim-dummy-",
                    },
                }
                (base / MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                return base

            v1_dir = _make_updatable_mod(root / "ModV1", "0.1.0")
            v2_dir = _make_updatable_mod(root / "ModV2", "0.2.0")

            # Build ZIP with single top-level wrapper folder
            v1_zip = root / "palim-dummy-0.1.0.zip"
            with zipfile.ZipFile(v1_zip, "w") as zf:
                for p in v1_dir.rglob("*"):
                    if p.is_file():
                        zf.write(p, arcname=f"palim-dummy/{p.relative_to(v1_dir).as_posix()}")
            v1_sha = hashlib.sha256(v1_zip.read_bytes()).hexdigest().lower()

            # Wrong SHA-256 must fail
            with self.assertRaises(ValueError):
                mgr.install_module_from_archive(v1_zip, expected_sha256="0" * 64)

            # ZipSlip traversal archive must fail
            evil_zip = root / "evil.zip"
            with zipfile.ZipFile(evil_zip, "w") as zf:
                zf.writestr("../escape.txt", b"evil")
            with self.assertRaises(ValueError):
                mgr.install_module_from_archive(evil_zip)

            inst1 = mgr.install_module_from_archive(v1_zip, expected_sha256=v1_sha, drafts_root=drafts_root)
            self.assertEqual(inst1["version"], "0.1.0")

            # Create a draft whose sandbox is initially reported as running
            sb_dir = root / "Sandbox1"
            sb_dir.mkdir(parents=True)
            d1_dir = drafts_root / "draft-1"
            d1_dir.mkdir(parents=True)
            (d1_dir / "palim.profile.yaml").write_text("schema_version: 1\n", encoding="utf-8")
            (d1_dir / "draft.json").write_text(
                json.dumps({"draft_id": "draft-1", "module_id": "palim-dummy", "sandbox_dir": str(sb_dir)}),
                encoding="utf-8",
            )

            v2_zip = root / "palim-dummy-0.2.0.zip"
            with zipfile.ZipFile(v2_zip, "w") as zf:
                for p in v2_dir.rglob("*"):
                    if p.is_file():
                        zf.write(p, arcname=p.relative_to(v2_dir).as_posix())
            v2_bytes = v2_zip.read_bytes()
            v2_sha = hashlib.sha256(v2_bytes).hexdigest().lower()

            fake_release = {
                "tag_name": "v0.2.0",
                "html_url": "https://example.invalid/rel/v0.2.0",
                "assets": [
                    {
                        "name": "palim-dummy-0.2.0.zip",
                        "browser_download_url": "https://example.invalid/palim-dummy-0.2.0.zip",
                    },
                    {
                        "name": "palim-dummy-0.2.0.zip.sha256",
                        "browser_download_url": "https://example.invalid/palim-dummy-0.2.0.zip.sha256",
                    },
                ],
            }

            def _fake_opener(req, timeout=15.0):  # noqa: ANN001
                url = req.full_url if hasattr(req, "full_url") else str(req)
                if url.endswith("/releases/latest"):
                    return io.BytesIO(json.dumps(fake_release).encode("utf-8"))
                if url.endswith(".sha256"):
                    return io.BytesIO(f"{v2_sha}  palim-dummy-0.2.0.zip\n".encode("utf-8"))
                if url.endswith(".zip"):
                    return io.BytesIO(v2_bytes)
                raise AssertionError(f"Unexpected URL: {url}")

            # Running game blocks update cleanly
            _make_updatable_mod(mgr.modules_dir / "palim-dummy", "0.1.0", running_pid=1234)
            with self.assertRaises(RuntimeError) as lock_ctx:
                mgr.update_module_from_release("palim-dummy", drafts_root=drafts_root, opener=_fake_opener)
            self.assertIn("запущена игра", str(lock_ctx.exception))

            # Once game stops, update succeeds atomically and syncs Zone 2 on idle drafts
            _make_updatable_mod(mgr.modules_dir / "palim-dummy", "0.1.0", running_pid=None)
            upd_res = mgr.update_module_from_release("palim-dummy", drafts_root=drafts_root, opener=_fake_opener)
            self.assertTrue(upd_res["updated"])
            self.assertEqual(upd_res["version"], "0.2.0")
            self.assertEqual(mgr.get_client("palim-dummy").version()["version"], "0.2.0")
            self.assertEqual((d1_dir / "synced_ver.txt").read_text(encoding="utf-8"), "0.2.0")

    def test_sibling_auto_discovery_scans_palim_modules_and_skips_palim_core(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mono_public = root / "public"
            hub_repo = mono_public / "palimpsest"
            hub_repo.mkdir(parents=True)
            (mono_public / "palim-core" / "palim_core").mkdir(parents=True)
            _write_dummy_module(mono_public / "palim-unity", mod_id="palim-unity", version="0.1.0")
            _write_dummy_module(mono_public / "palim-godot", mod_id="palim-godot", version="0.1.0")

            mgr = ModuleManager(hub_root=root / "HubData", repo_root=hub_repo, auto_discover_siblings=True)
            resolved = mgr.resolve_modules()
            self.assertEqual(sorted(resolved.keys()), ["palim-godot", "palim-unity"])
            self.assertEqual(resolved["palim-unity"]["source"], "dev_override")
            self.assertEqual(resolved["palim-godot"]["source"], "dev_override")


if __name__ == "__main__":
    unittest.main()
