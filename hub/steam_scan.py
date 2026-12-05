#!/usr/bin/env python3
"""Engine-agnostic Steam library scanner and module detect router for Palimpsest."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from hub.module_client import ModuleCliClient, ModuleContractError
from hub.module_manager import ModuleManager


def _steam_root_candidates() -> list[Path]:
    cands: list[Path] = []
    if os.name == "nt":
        for env_key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "").strip()
            if base:
                cands.append(Path(base) / "Steam")
        for drive in ("C", "D", "E", "F"):
            cands.append(Path(f"{drive}:/Steam"))
            cands.append(Path(f"{drive}:/SteamLibrary"))
            cands.append(Path(f"{drive}:/Games/Steam"))
        try:
            import winreg  # type: ignore[import-not-found]

            for hive, subkey in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam"),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, "SteamPath")
                        if isinstance(val, str) and val.strip():
                            cands.append(Path(val))
                except OSError:
                    continue
        except ImportError:
            pass
    else:
        cands.extend(
            [
                Path.home() / ".local" / "share" / "Steam",
                Path.home() / ".steam" / "steam",
            ]
        )

    out: list[Path] = []
    seen: set[Path] = set()
    for p in cands:
        try:
            rp = p.expanduser().resolve()
        except OSError:
            continue
        if rp not in seen and rp.is_dir():
            seen.add(rp)
            out.append(rp)
    return out


def _parse_libraryfolders_vdf(vdf_path: Path) -> list[Path]:
    text = vdf_path.read_text(encoding="utf-8", errors="replace")
    paths: list[Path] = []
    for match in re.finditer(r'"path"\s+"([^"]+)"', text):
        raw = match.group(1).replace("\\\\", "\\")
        p = Path(raw).expanduser()
        if p.is_dir():
            paths.append(p.resolve())
    return paths


def _matches_module_signatures(game_dir: Path, manifest: dict[str, Any]) -> bool:
    """Fast pre-filter using declarative detectSignatures from palim-module.json."""
    sig = manifest.get("detectSignatures")
    if not isinstance(sig, dict):
        return True
    any_files = sig.get("anyFiles") or ()
    any_dirs = sig.get("anyDirs") or ()
    if not any_files and not any_dirs:
        return True

    for pat in any_files:
        if any(p.is_file() for p in game_dir.glob(str(pat))):
            return True
    for pat in any_dirs:
        if any(p.is_dir() for p in game_dir.glob(str(pat))):
            return True
    return False


def _probe_dir_with_modules(
    game_dir: Path,
    clients: list[ModuleCliClient],
    *,
    force_probe: bool = False,
) -> dict[str, Any] | None:
    """Probes game_dir across registered modules via `detect --json`."""
    fallback_unsupported: dict[str, Any] | None = None
    for client in clients:
        if not force_probe and not _matches_module_signatures(game_dir, client.manifest):
            continue
        try:
            det = client.detect(game_dir)
        except (ModuleContractError, OSError, ValueError):
            continue

        entry = {
            "name": str(det.get("game_name") or game_dir.name),
            "game_dir": str(game_dir),
            "exe_name": det.get("exe_name"),
            "engine": det.get("engine"),
            "runtime": str(det.get("runtime") or "unknown"),
            "unity_version": str(det.get("unity_version") or "unknown"),
            "arch": str(det.get("arch") or "unknown"),
            "suggested_mod_name": det.get("suggested_mod_name"),
            "has_bepinex": bool(det.get("has_bepinex")),
            "supported": bool(det.get("supported")),
            "reason": det.get("reason"),
            "module_id": client.module_id,
            "module_name": str(client.manifest.get("name") or client.module_id),
        }
        if entry["supported"]:
            return entry
        if entry["engine"] is not None and fallback_unsupported is None:
            fallback_unsupported = entry

    return fallback_unsupported


def discover_steam_games(
    manager: ModuleManager,
    *,
    extra_roots: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """Scans Steam libraries and extra_roots, routing detection through active Palim modules."""
    clients = manager.get_clients()
    candidate_dirs: list[tuple[Path, bool]] = []
    seen: set[Path] = set()

    def _add_candidate(path: Path, force_probe: bool) -> None:
        try:
            rp = path.expanduser().resolve()
        except OSError:
            return
        if rp.is_dir() and rp not in seen:
            seen.add(rp)
            candidate_dirs.append((rp, force_probe))

    steam_libs: list[Path] = []
    for root in _steam_root_candidates():
        steam_libs.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            steam_libs.extend(_parse_libraryfolders_vdf(vdf))

    seen_libs: set[Path] = set()
    for lib in steam_libs:
        if lib in seen_libs:
            continue
        seen_libs.add(lib)
        steamapps = lib / "steamapps"
        if not steamapps.is_dir():
            continue
        for acf in sorted(steamapps.glob("appmanifest_*.acf")):
            text = acf.read_text(encoding="utf-8", errors="replace")
            m_dir = re.search(r'"installdir"\s+"([^"]+)"', text)
            if m_dir:
                _add_candidate(steamapps / "common" / m_dir.group(1), False)
        common_dir = steamapps / "common"
        if common_dir.is_dir():
            for child in sorted(common_dir.iterdir()):
                if child.is_dir():
                    _add_candidate(child, False)

    for raw_extra in extra_roots or ():
        ep = raw_extra.expanduser().resolve()
        if not ep.is_dir():
            continue
        # If the user picked a parent library folder, check direct children too
        direct = _probe_dir_with_modules(ep, clients, force_probe=True)
        if direct is not None:
            _add_candidate(ep, True)
            continue
        matched_child = False
        for child in sorted(ep.iterdir()):
            if child.is_dir() and _probe_dir_with_modules(child, clients, force_probe=False) is not None:
                _add_candidate(child, True)
                matched_child = True
        if not matched_child:
            _add_candidate(ep, True)

    games: list[dict[str, Any]] = []
    for gdir, force_probe in candidate_dirs:
        probed = _probe_dir_with_modules(gdir, clients, force_probe=force_probe)
        if probed is not None:
            games.append(probed)

    games.sort(key=lambda g: (not g["supported"], str(g["name"]).lower()))
    return games


def inspect_single_game(manager: ModuleManager, game_dir: Path) -> dict[str, Any]:
    """Probes one user-specified game directory via registered modules."""
    gdir = game_dir.expanduser().resolve()
    if not gdir.is_dir():
        raise FileNotFoundError(f"Папка игры не найдена: {gdir}")

    clients = manager.get_clients()
    probed = _probe_dir_with_modules(gdir, clients, force_probe=True)
    if probed is not None:
        return probed

    return {
        "name": gdir.name,
        "game_dir": str(gdir),
        "exe_name": None,
        "engine": None,
        "runtime": "unknown",
        "unity_version": "unknown",
        "arch": "unknown",
        "suggested_mod_name": None,
        "has_bepinex": False,
        "supported": False,
        "reason": "Ни один из подключённых модулей Palim не распознал игру в этой папке.",
        "module_id": None,
        "module_name": None,
    }
