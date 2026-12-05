#!/usr/bin/env python3
"""Unit tests for hub.steam_scan."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hub.module_client import MANIFEST_FILENAME
from hub.module_manager import ModuleManager
from hub.steam_scan import _parse_libraryfolders_vdf, discover_steam_games, inspect_single_game


def _write_probe_module(root: Path, log_file: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "probe.py").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        f"log = Path({json.dumps(str(log_file))})\n"
        "cmd = sys.argv[1]\n"
        "if cmd == 'detect':\n"
        "    gdir = Path(sys.argv[sys.argv.index('--game-dir') + 1])\n"
        "    with log.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(str(gdir) + '\\n')\n"
        "    is_ok = (gdir / 'MyEngine.dll').is_file()\n"
        "    print(json.dumps({'ok': True, 'command': 'detect', 'supported': is_ok, 'engine': 'myeng' if is_ok else None, 'runtime': 'mono' if is_ok else 'unknown', 'unity_version': '2022.3', 'game_name': gdir.name, 'exe_name': f'{gdir.name}.exe' if is_ok else None, 'arch': 'x64' if is_ok else 'unknown', 'suggested_mod_name': f'{gdir.name}Mod'}))\n"
        "else:\n"
        "    print(json.dumps({'ok': True, 'command': cmd}))\n",
        encoding="utf-8",
    )
    manifest = {
        "id": "palim-probe",
        "name": "Palim: Probe",
        "version": "0.1.0",
        "contractVersion": "1.0",
        "minHubVersion": "0.1.0",
        "engine": "myeng",
        "toolPrefix": "probe_",
        "entrypoint": {"runtime": "python", "script": "probe.py"},
        "commands": ["version", "detect"],
        "detectSignatures": {"anyFiles": ["MyEngine.dll"]},
        "supportedRuntimes": ["myeng-v1"],
        "devmcp": {
            "defaultPort": 27015,
            "portRange": [27015, 27099],
            "protocolVersion": "2024-11-05",
            "canonicalTools": ["get_scene_tree", "inspect_obj", "execute_script", "take_screenshot", "get_logs"],
            "toolsManifest": "tools.json",
        },
    }
    (root / MANIFEST_FILENAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


class SteamScanTests(unittest.TestCase):
    def test_vdf_parsing_signature_prefilter_and_extra_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            probe_log = root / "probe_calls.txt"
            mod_dir = _write_probe_module(root / "ProbeMod", probe_log)

            steam_lib = root / "SteamLib"
            common = steam_lib / "steamapps" / "common"
            matching_game = common / "AlphaGame"
            matching_game.mkdir(parents=True)
            (matching_game / "MyEngine.dll").write_bytes(b"ENG")
            (matching_game / "AlphaGame.exe").write_bytes(b"MZ")

            non_matching = common / "UnrealGame"
            non_matching.mkdir(parents=True)
            (non_matching / "UnrealGame.exe").write_bytes(b"MZ")

            vdf = steam_lib / "steamapps" / "libraryfolders.vdf"
            vdf.write_text(f'"libraryfolders"\n{{\n  "0" {{ "path" "{str(steam_lib).replace(chr(92), chr(92)*2)}" }}\n}}\n', encoding="utf-8")
            self.assertEqual(_parse_libraryfolders_vdf(vdf), [steam_lib.resolve()])

            mgr = ModuleManager(hub_root=root / "Hub", auto_discover_siblings=False)
            mgr.set_dev_override(mod_dir)

            with mock.patch("hub.steam_scan._steam_root_candidates", return_value=[steam_lib]):
                games = discover_steam_games(mgr)

            self.assertEqual(len(games), 1)
            self.assertEqual(games[0]["name"], "AlphaGame")
            self.assertEqual(games[0]["module_id"], "palim-probe")

            # Signature pre-filter skipped spawning detect for UnrealGame
            called_dirs = probe_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(called_dirs, [str(matching_game.resolve())])

            unknown_dir = root / "UnknownGame"
            unknown_dir.mkdir()
            unk = inspect_single_game(mgr, unknown_dir)
            self.assertFalse(unk["supported"])
            self.assertIsNone(unk["module_id"])


if __name__ == "__main__":
    unittest.main()
