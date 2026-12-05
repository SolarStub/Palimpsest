#!/usr/bin/env python3
"""Draft lifecycle manager for Palimpsest in %LOCALAPPDATA%/Palimpsest/drafts/<draft_id>/."""

from __future__ import annotations

import json
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from hub.fs_utils import allocate_port, default_hub_data_root, rmtree_safe, slugify_name
from hub.module_client import ModuleCliClient, ModuleContractError
from hub.module_manager import ModuleManager

DRAFT_META_FILENAME = "draft.json"
SAVES_META_FILENAME = "saves_backup_meta.json"


def default_drafts_root(hub_root: Path | None = None) -> Path:
    """Returns %LOCALAPPDATA%/Palimpsest/drafts (or <hub_root>/drafts)."""
    base = (hub_root or default_hub_data_root()).expanduser().resolve()
    return base / "drafts"


def _validate_draft_id(draft_id: str) -> str:
    cleaned = draft_id.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or any(ord(ch) < 32 for ch in cleaned)
    ):
        raise ValueError(f"Некорректный идентификатор черновика: '{draft_id}'")
    return cleaned


def _resolve_draft_dir(draft_id: str, drafts_root: Path | None = None) -> Path:
    safe_id = _validate_draft_id(draft_id)
    root = (drafts_root or default_drafts_root()).expanduser().resolve()
    cand = (root / safe_id).resolve()
    if not cand.is_relative_to(root) or cand == root:
        raise ValueError(f"Некорректный путь черновика: {cand}")
    return cand


def _generate_draft_id(game_name: str, drafts_root: Path) -> str:
    slug = slugify_name(game_name, "ModDraft")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base_id = f"{slug}-{stamp}"
    cand = base_id
    counter = 1
    while (drafts_root / cand).exists():
        counter += 1
        cand = f"{base_id}-{counter}"
    return cand


def _load_draft_json(draft_dir: Path) -> dict[str, Any]:
    meta_path = draft_dir / DRAFT_META_FILENAME
    if not meta_path.is_file():
        raise FileNotFoundError(f"Метаданные черновика не найдены: {meta_path}")
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Повреждён файл метаданных черновика: {meta_path}")
    return data


def _save_draft_json(draft_dir: Path, data: dict[str, Any]) -> Path:
    meta_path = draft_dir / DRAFT_META_FILENAME
    meta_path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return meta_path


def _enrich_draft_summary(draft_dir: Path, raw: dict[str, Any]) -> dict[str, Any]:
    sandbox_raw = raw.get("sandbox_dir")
    sandbox_path = Path(str(sandbox_raw)) if sandbox_raw else None
    has_profile = (draft_dir / "palim.profile.yaml").is_file() or any(draft_dir.glob("*.profile.yaml"))
    has_backup = (draft_dir / SAVES_META_FILENAME).is_file()
    return {
        **raw,
        "draft_dir": str(draft_dir),
        "sandbox_exists": bool(sandbox_path and sandbox_path.is_dir()),
        "workspace_exists": has_profile,
        "indexed": (draft_dir / "docs" / "game-internals" / "INDEX-LLM.md").is_file(),
        "has_saves_backup": has_backup,
        "has_built_dll": bool(raw.get("has_built_dll", False)),
        "has_log": bool(raw.get("has_log", False)),
    }


def list_drafts(*, drafts_root: Path | None = None) -> list[dict[str, Any]]:
    """Lists all drafts stored in drafts_root sorted by updated_at descending."""
    root = (drafts_root or default_drafts_root()).expanduser().resolve()
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        if not (entry / DRAFT_META_FILENAME).is_file():
            continue
        try:
            raw = _load_draft_json(entry)
            items.append(_enrich_draft_summary(entry, raw))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    items.sort(key=lambda d: str(d.get("updated_at") or d.get("created_at") or ""), reverse=True)
    return items


def get_draft(draft_id: str, *, drafts_root: Path | None = None) -> dict[str, Any]:
    """Loads and enriches a single draft by draft_id."""
    draft_dir = _resolve_draft_dir(draft_id, drafts_root=drafts_root)
    raw = _load_draft_json(draft_dir)
    return _enrich_draft_summary(draft_dir, raw)


def _select_module_for_game(
    manager: ModuleManager,
    game_dir: Path,
    *,
    module_id: str | None = None,
) -> tuple[ModuleCliClient, dict[str, Any]]:
    if module_id:
        client = manager.get_client(module_id)
        det = client.detect(game_dir)
        return client, det

    for client in manager.get_clients():
        try:
            det = client.detect(game_dir)
        except (ModuleContractError, OSError, ValueError):
            continue
        if det.get("supported"):
            return client, det
    raise ValueError(f"Ни один из активных модулей Palim не поддерживает игру: {game_dir}")


def create_draft(
    original_game_dir: Path,
    *,
    manager: ModuleManager,
    module_id: str | None = None,
    mod_name: str | None = None,
    sandbox_dir: Path | None = None,
    sandbox_root: Path | None = None,
    sandbox_mode: str = "auto",
    save_dir: Path | None = None,
    save_mode: str = "fork",
    brief_text: str = "",
    provider_id: str | None = None,
    run_index: bool = True,
    prepare_env: bool = True,
    drafts_root: Path | None = None,
) -> dict[str, Any]:
    """Creates a new isolated draft workspace and sandbox strictly via ModuleCliClient."""
    orig = original_game_dir.expanduser().resolve()
    client, det = _select_module_for_game(manager, orig, module_id=module_id)
    if not det.get("supported"):
        raise ValueError(str(det.get("reason") or f"Игра не поддерживается модулем {client.module_id}."))

    d_root = (drafts_root or default_drafts_root(manager.hub_root)).expanduser().resolve()
    d_root.mkdir(parents=True, exist_ok=True)

    devmcp_cfg = client.manifest.get("devmcp") or {}
    default_port = int(devmcp_cfg.get("defaultPort") or 27015)
    devmcp_token = secrets.token_hex(16) if devmcp_cfg.get("supportsAuthToken") else None
    port_range = devmcp_cfg.get("portRange") or [default_port, 27099]
    existing_ports = {
        int(d["devmcp_port"])
        for d in list_drafts(drafts_root=d_root)
        if isinstance(d.get("devmcp_port"), int)
    }
    port = allocate_port(
        default_port,
        min_port=int(port_range[0]),
        max_port=int(port_range[1]),
        used_ports=existing_ports,
    )

    game_name = str(det.get("game_name") or orig.name)
    draft_id = _generate_draft_id(game_name, d_root)
    draft_dir = (d_root / draft_id).resolve()

    safe_mod_name = mod_name or str(det.get("suggested_mod_name") or f"{slugify_name(game_name, 'MyGame')}Mod")

    if sandbox_dir is not None:
        target_sandbox = sandbox_dir.expanduser().resolve()
    else:
        est_args = [
            "estimate",
            "--game-dir",
            str(orig),
            "--game-name",
            game_name,
            "--mode",
            sandbox_mode,
            "--suffix",
            draft_id[-6:],
        ]
        if sandbox_root is not None:
            est_args.extend(["--sandbox-root", str(sandbox_root.expanduser().resolve())])
        est_res = client.run_json("sandbox", est_args)
        target_sandbox = Path(str(est_res["sandbox_dir"])).expanduser().resolve()

    created_sandbox = False
    try:
        sb_args = [
            "create",
            "--game-dir",
            str(orig),
            "--sandbox-dir",
            str(target_sandbox),
            "--game-name",
            game_name,
            "--mode",
            sandbox_mode,
        ]
        sb_res = client.run_json("sandbox", sb_args)
        created_sandbox = True

        env_res: dict[str, Any] | None = None
        if prepare_env:
            prereq_args = [
                "--game-dir",
                str(target_sandbox),
                "--install-loader",
                "--deploy-devmcp",
                "--port",
                str(port),
            ]
            if devmcp_token:
                prereq_args.extend(["--token", devmcp_token])
            env_res = client.run_json("prereqs", prereq_args)

        init_args = [
            "--game-dir",
            str(target_sandbox),
            "--target",
            str(draft_dir),
            "--mod-name",
            safe_mod_name,
            "--port",
            str(port),
            "--force",
        ]
        if run_index:
            init_args.append("--index")
        boot_res = client.run_json("init", init_args)

        saves_res: dict[str, Any] | None = None
        if save_dir is not None and save_mode != "none":
            saves_res = client.run_json(
                "saves",
                [
                    "prepare",
                    "--save-dir",
                    str(save_dir.expanduser().resolve()),
                    "--draft-dir",
                    str(draft_dir),
                    "--mode",
                    save_mode,
                    "--sandbox-dir",
                    str(target_sandbox),
                    "--game-dir",
                    str(orig),
                ],
            )

        now_iso = datetime.now().isoformat(timespec="seconds")
        record: dict[str, Any] = {
            "draft_id": draft_id,
            "module_id": client.module_id,
            "engine": det.get("engine"),
            "runtime": det.get("runtime"),
            "game_name": game_name,
            "exe_name": det.get("exe_name"),
            "unity_version": det.get("unity_version"),
            "mod_name": safe_mod_name,
            "original_game_dir": str(orig),
            "sandbox_dir": str(target_sandbox),
            "sandbox_mode": sb_res.get("effective_mode", sandbox_mode),
            "steam_appid": sb_res.get("steam_appid"),
            "save_dir": str(save_dir.expanduser().resolve()) if save_dir is not None else None,
            "active_save_dir": saves_res.get("active_save_dir") if saves_res else None,
            "save_mode": save_mode,
            "devmcp_port": port,
            "devmcp_token": devmcp_token,
            "hub_root": str(manager.hub_root),
            "brief_text": brief_text,
            "provider_id": provider_id,
            "status": "active",
            "promoted_dir": None,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        _save_draft_json(draft_dir, record)
        return {
            **_enrich_draft_summary(draft_dir, record),
            "sandbox": sb_res,
            "saves": saves_res,
            "environment": env_res,
            "bootstrap": boot_res,
        }
    except Exception:
        if draft_dir.exists():
            rmtree_safe(draft_dir)
        if created_sandbox and target_sandbox.exists():
            try:
                client.run_json(
                    "sandbox",
                    ["remove", "--sandbox-dir", str(target_sandbox), "--game-dir", str(orig)],
                )
            except Exception:
                pass
        raise


def update_draft(
    draft_id: str,
    updates: dict[str, Any],
    *,
    drafts_root: Path | None = None,
) -> dict[str, Any]:
    """Updates editable metadata fields of an existing draft."""
    draft_dir = _resolve_draft_dir(draft_id, drafts_root=drafts_root)
    data = _load_draft_json(draft_dir)
    allowed_keys = {
        "brief_text",
        "provider_id",
        "mod_name",
        "save_dir",
        "active_save_dir",
        "save_mode",
        "status",
        "promoted_dir",
    }
    for key, val in updates.items():
        if key in allowed_keys:
            data[key] = val
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    _save_draft_json(draft_dir, data)
    return _enrich_draft_summary(draft_dir, data)


def delete_draft(
    draft_id: str,
    *,
    manager: ModuleManager,
    restore_saves: bool = False,
    kill_running: bool = False,
    delete_sandbox: bool = True,
    drafts_root: Path | None = None,
) -> dict[str, Any]:
    """Deletes a draft workspace and its isolated sandbox via its owning module CLI."""
    draft_dir = _resolve_draft_dir(draft_id, drafts_root=drafts_root)
    data = _load_draft_json(draft_dir)

    client = manager.get_client(str(data.get("module_id") or "") or None)
    raw_sandbox = data.get("sandbox_dir")
    sandbox_dir = Path(str(raw_sandbox)).expanduser().resolve() if raw_sandbox else None
    raw_orig = data.get("original_game_dir")
    orig_dir = Path(str(raw_orig)).expanduser().resolve() if raw_orig else None

    restored_info: dict[str, Any] | None = None
    if restore_saves:
        sav_st = client.run_json("saves", ["status", "--draft-dir", str(draft_dir)])
        if sav_st.get("has_backup"):
            rest_args = ["restore", "--draft-dir", str(draft_dir)]
            if sandbox_dir is not None:
                rest_args.extend(["--sandbox-dir", str(sandbox_dir)])
            restored_info = client.run_json("saves", rest_args)

    sandbox_removed: dict[str, Any] | None = None
    if delete_sandbox and sandbox_dir is not None and sandbox_dir.exists():
        rm_args = ["remove", "--sandbox-dir", str(sandbox_dir)]
        if orig_dir is not None:
            rm_args.extend(["--game-dir", str(orig_dir)])
        if kill_running:
            rm_args.append("--kill-running")
        sandbox_removed = client.run_json("sandbox", rm_args)

    rmtree_safe(draft_dir)
    return {
        "deleted": True,
        "draft_id": draft_id,
        "restored_saves": restored_info,
        "sandbox_removed": sandbox_removed,
    }
