#!/usr/bin/env python3
"""
Python Service API exposed to the Palimpsest WebView2 frontend (pywebview js_api / local HTTP bridge).

Pure Hub orchestrator: communicates with engine modules strictly via ModuleCliClient (--json).
"""

from __future__ import annotations

import functools
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from hub.drafts import (
    create_draft,
    delete_draft,
    get_draft,
    list_drafts,
    update_draft,
)
from hub.fs_utils import default_hub_data_root
from hub.module_client import ModuleCliClient, ModuleContractError
from hub.module_manager import ModuleManager
from hub.providers import detect_all_providers, get_provider
from hub.steam_scan import discover_steam_games, inspect_single_game


def _get_ui_logger() -> logging.Logger:
    logger = logging.getLogger("palimpsest.ui")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    try:
        log_dir = default_hub_data_root()
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_dir / "ui.log", encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    return logger


_UI_LOGGER = _get_ui_logger()


def _api_action(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            res = fn(*args, **kwargs)
            if "ok" not in res:
                return {"ok": True, **res}
            return res
        except Exception as exc:  # noqa: BLE001
            _UI_LOGGER.exception("PalimUiApi.%s failed: %s", fn.__name__, exc)
            return {
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
            }

    return wrapper


class PalimUiApi:
    """Backend service API for Palimpsest WebView2 shell."""

    def __init__(
        self,
        *,
        hub_root: Path | None = None,
        module_root: Path | None = None,
        drafts_root: Path | None = None,
        sandbox_root: Path | None = None,
        auto_discover_siblings: bool = True,
    ) -> None:
        resolved_hub = (hub_root or default_hub_data_root()).expanduser().resolve()
        self.manager = ModuleManager(hub_root=resolved_hub, auto_discover_siblings=auto_discover_siblings)
        if module_root is not None:
            self.manager.set_dev_override(module_root)
        self.drafts_root = (
            drafts_root.expanduser().resolve() if drafts_root is not None else (resolved_hub / "drafts")
        )
        self.sandbox_root = sandbox_root.expanduser().resolve() if sandbox_root is not None else None
        self._window: Any = None

    def attach_window(self, window: Any) -> None:
        """Attaches pywebview window instance for native file/folder dialogs."""
        self._window = window

    def _module_for_draft(self, draft: dict[str, Any]) -> ModuleCliClient:
        mod_id = str(draft.get("module_id") or "").strip() or None
        return self.manager.get_client(mod_id)

    @staticmethod
    def _hub_check_dotnet_sdk() -> dict[str, Any]:
        dotnet_exe = shutil.which("dotnet")
        if not dotnet_exe:
            return {"installed": False, "meets_requirement": False, "version": None, "source": "hub"}
        try:
            proc = subprocess.run(
                [dotnet_exe, "--list-sdks"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode != 0:
                return {"installed": False, "meets_requirement": False, "version": None, "source": "hub"}
            versions: list[str] = []
            for line in (proc.stdout or "").splitlines():
                part = line.strip().split(" ", 1)[0].strip()
                if re.fullmatch(r"\d+\.\d+\.\S+", part):
                    versions.append(part)
            best = versions[-1] if versions else None
            meets = any(int(v.split(".")[0]) >= 8 for v in versions if v.split(".")[0].isdigit())
            return {"installed": bool(versions), "meets_requirement": meets, "version": best, "source": "hub"}
        except (OSError, subprocess.TimeoutExpired):
            return {"installed": False, "meets_requirement": False, "version": None, "source": "hub"}

    @staticmethod
    def _hub_install_dotnet_sdk() -> dict[str, Any]:
        if os.name != "nt":
            raise RuntimeError("Автоустановка .NET SDK поддерживается только на Windows (winget).")
        winget = shutil.which("winget")
        if not winget:
            raise RuntimeError(
                "Утилита winget не найдена. Установите .NET SDK 8.0 вручную: https://dotnet.microsoft.com/en-us/download/dotnet/8.0"
            )
        proc = subprocess.run(
            [
                winget,
                "install",
                "--id",
                "Microsoft.DotNet.SDK.8",
                "-e",
                "--accept-package-agreements",
                "--accept-source-agreements",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            msg = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"winget завершился с кодом {proc.returncode}: {msg}")
        sdk = PalimUiApi._hub_check_dotnet_sdk()
        return {"ok": bool(sdk.get("meets_requirement")), "sdk": sdk}

    def _check_sdk_prereq(self) -> dict[str, Any]:
        for client in self.manager.get_clients():
            if not client.has_command("prereqs"):
                continue
            try:
                res = client.run_json("prereqs")
            except (ModuleContractError, OSError, ValueError):
                continue
            sdk = res.get("dotnet_sdk")
            if isinstance(sdk, dict):
                return sdk
        return self._hub_check_dotnet_sdk()

    @_api_action
    def get_initial_state(self) -> dict[str, Any]:
        modules = self.manager.list_modules()
        return {
            "platform": sys.platform,
            "hub_root": str(self.manager.hub_root),
            "modules": modules,
            "catalog": self.manager.list_catalog_modules(),
            "compatibility": self.manager.check_compatibility(run_doctor=False),
            "dotnet": self._check_sdk_prereq(),
            "providers": detect_all_providers(),
            "default_provider_id": self.manager.get_default_provider(),
            "drafts": list_drafts(drafts_root=self.drafts_root),
        }

    @_api_action
    def list_modules(self) -> dict[str, Any]:
        return {"modules": self.manager.list_modules()}

    def _module_state_payload(self) -> dict[str, Any]:
        return {
            "modules": self.manager.list_modules(),
            "catalog": self.manager.list_catalog_modules(),
            "compatibility": self.manager.check_compatibility(run_doctor=False),
        }

    @_api_action
    def set_module_dev_override(self, module_dir: str) -> dict[str, Any]:
        if not str(module_dir or "").strip():
            raise ValueError("Не указан путь к локальной папке модуля.")
        entry = self.manager.set_dev_override(Path(module_dir))
        synced = self.manager.sync_module_drafts(str(entry["id"]), drafts_root=self.drafts_root)
        return {"module": entry, "synced_drafts": synced, **self._module_state_payload()}

    @_api_action
    def clear_module_dev_override(self, module_id: str) -> dict[str, Any]:
        res = self.manager.clear_dev_override(module_id)
        synced = self.manager.sync_module_drafts(module_id, drafts_root=self.drafts_root)
        return {**res, "synced_drafts": synced, **self._module_state_payload()}

    @_api_action
    def install_module_from_dir(self, source_dir: str) -> dict[str, Any]:
        if not str(source_dir or "").strip():
            raise ValueError("Не указана папка распакованного модуля.")
        res = self.manager.install_module_from_dir(Path(source_dir), overwrite=True, drafts_root=self.drafts_root)
        clr = self.manager.clear_dev_override(str(res["id"]))
        synced = self.manager.sync_module_drafts(str(res["id"]), drafts_root=self.drafts_root)
        return {
            **res,
            "cleared_dev_override": bool(clr.get("cleared")),
            "synced_drafts": synced,
            **self._module_state_payload(),
        }

    @_api_action
    def install_module_archive(self, archive_path: str, expected_sha256: str | None = None) -> dict[str, Any]:
        if not str(archive_path or "").strip():
            raise ValueError("Не указан путь к ZIP-архиву модуля.")
        res = self.manager.install_module_from_archive(
            Path(archive_path),
            expected_sha256=expected_sha256,
            overwrite=True,
            drafts_root=self.drafts_root,
        )
        clr = self.manager.clear_dev_override(str(res["id"]))
        synced = self.manager.sync_module_drafts(str(res["id"]), drafts_root=self.drafts_root)
        return {
            **res,
            "cleared_dev_override": bool(clr.get("cleared")),
            "synced_drafts": synced,
            **self._module_state_payload(),
        }

    @_api_action
    def check_module_updates(self, module_id: str | None = None) -> dict[str, Any]:
        targets = [self.manager.list_module_entry(module_id)] if module_id else self.manager.list_modules()
        updates: list[dict[str, Any]] = []
        for mod in targets:
            mid = str(mod["id"])
            if not isinstance(mod.get("update"), dict):
                continue
            try:
                updates.append(self.manager.check_module_update(mid))
            except Exception as exc:  # noqa: BLE001
                updates.append({"id": mid, "update_available": False, "error": str(exc)})
        return {"updates": updates}

    @_api_action
    def update_module(self, module_id: str) -> dict[str, Any]:
        if not str(module_id or "").strip():
            raise ValueError("Не указан идентификатор модуля.")
        res = self.manager.update_module_from_release(module_id, drafts_root=self.drafts_root, sync_drafts=True)
        return {**res, **self._module_state_payload()}

    @_api_action
    def list_module_catalog(self) -> dict[str, Any]:
        return {"catalog": self.manager.list_catalog_modules()}

    @_api_action
    def install_module_from_catalog(
        self,
        module_id: str,
        repo: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if not str(module_id or "").strip():
            raise ValueError("Не указан идентификатор модуля.")
        res = self.manager.install_module_from_release(
            module_id,
            repo=repo,
            drafts_root=self.drafts_root,
            expected_sha256=expected_sha256,
            sync_drafts=True,
        )
        clr = self.manager.clear_dev_override(str(res["id"]))
        return {
            **res,
            "cleared_dev_override": bool(clr.get("cleared")),
            "modules": self.manager.list_modules(),
            "catalog": self.manager.list_catalog_modules(),
            "compatibility": self.manager.check_compatibility(run_doctor=False),
        }

    @_api_action
    def get_compatibility_report(self, run_doctor: bool = True) -> dict[str, Any]:
        return {
            "compatibility": self.manager.check_compatibility(run_doctor=run_doctor),
            "dotnet": self._check_sdk_prereq(),
        }

    @_api_action
    def set_default_provider(self, provider_id: str | None) -> dict[str, Any]:
        providers = detect_all_providers()
        clean = str(provider_id).strip() if isinstance(provider_id, str) and provider_id.strip() else None
        if clean is not None and not any(p["provider_id"] == clean for p in providers):
            raise ValueError(f"Неизвестный ИИ-провайдер: {clean}")
        saved = self.manager.set_default_provider(clean)
        return {"default_provider_id": saved, "providers": providers}

    @_api_action
    def scan_games(self, extra_dirs: list[str] | None = None) -> dict[str, Any]:
        roots = [Path(p) for p in (extra_dirs or []) if str(p).strip()]
        games = discover_steam_games(self.manager, extra_roots=roots)
        return {"games": games}

    @_api_action
    def inspect_single_game(self, game_dir: str) -> dict[str, Any]:
        game = inspect_single_game(self.manager, Path(game_dir))
        return {"game": game}

    @_api_action
    def check_dotnet(self) -> dict[str, Any]:
        return {"dotnet": self._check_sdk_prereq()}

    @_api_action
    def install_dotnet(self) -> dict[str, Any]:
        for client in self.manager.get_clients():
            if not client.has_command("prereqs"):
                continue
            res = client.run_json("prereqs", ["--install-sdk"])
            install_res = res.get("sdk_install")
            sdk = res.get("dotnet_sdk") or {}
            if isinstance(install_res, dict):
                return {"ok": bool(install_res.get("ok", True)), "sdk": sdk, **install_res}
            return {"ok": bool(sdk.get("meets_requirement")), "sdk": sdk}
        return self._hub_install_dotnet_sdk()

    @staticmethod
    def _powershell_dialog(script: str) -> tuple[bool, str | None]:
        if os.name != "nt":
            return False, None
        ps_exe = shutil.which("powershell") or shutil.which("pwsh")
        if not ps_exe:
            return False, None
        utf8_prefix = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "$OutputEncoding = [System.Text.Encoding]::UTF8; "
        )
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [ps_exe, "-NoProfile", "-STA", "-Command", utf8_prefix + script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                check=False,
                creationflags=creation_flags,
            )
            if proc.returncode != 0:
                _UI_LOGGER.warning("PowerShell dialog failed (rc=%s): %s", proc.returncode, proc.stderr.strip())
                return False, None
            out = proc.stdout.strip()
            return True, (out if out else None)
        except (OSError, subprocess.TimeoutExpired) as exc:
            _UI_LOGGER.warning("PowerShell dialog error: %s", exc)
            return False, None

    def _pick_with_fallbacks(
        self,
        *,
        webview_picker: Callable[[Any], str | None],
        ps_script: str,
        tk_picker: Callable[[Any], str | None],
        unavailable_msg: str,
    ) -> dict[str, Any]:
        dialog_available = False
        selected: str | None = None

        is_real_webview_win = self._window is not None and type(self._window).__module__.startswith("webview.")
        if self._window is not None and (os.name != "nt" or not is_real_webview_win):
            try:
                selected = webview_picker(self._window)
                dialog_available = True
            except Exception as exc:  # noqa: BLE001
                _UI_LOGGER.warning("pywebview file dialog failed, falling back: %s", exc)
                selected = None

        if not dialog_available and os.name == "nt":
            ok_ps, ps_path = self._powershell_dialog(ps_script)
            if ok_ps:
                dialog_available = True
                selected = ps_path

        if not dialog_available:
            try:
                import tkinter as tk
                from tkinter import filedialog

                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                try:
                    selected = tk_picker(filedialog)
                    dialog_available = True
                finally:
                    root.destroy()
            except Exception as exc:  # noqa: BLE001
                _UI_LOGGER.warning("tkinter file dialog failed: %s", exc)
                selected = None

        if not dialog_available:
            return {"ok": False, "error": unavailable_msg}
        return {"path": selected}

    @_api_action
    def pick_folder(self, title: str = "Выберите папку") -> dict[str, Any]:
        def _wv_pick(win: Any) -> str | None:
            import webview  # type: ignore[import-not-found]

            dialog_type = getattr(webview, "FOLDER_DIALOG", 20)
            res = win.create_file_dialog(dialog_type)
            if isinstance(res, (list, tuple)) and res:
                return str(res[0])
            if isinstance(res, str) and res:
                return res
            return None

        safe_title = title.replace("'", "''")
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false; StartPosition='Manual'; Location=(New-Object System.Drawing.Point(-32000,-32000)); Size=(New-Object System.Drawing.Size(1,1))}; "
            "$owner.Show(); "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            f"$d.Description = '{safe_title}'; "
            "$d.ShowNewFolderButton = $true; "
            "try { if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath } } finally { $owner.Dispose() }"
        )
        return self._pick_with_fallbacks(
            webview_picker=_wv_pick,
            ps_script=ps_script,
            tk_picker=lambda fd: fd.askdirectory(title=title) or None,
            unavailable_msg="Системный диалог выбора папки недоступен — введите путь вручную в текстовое поле.",
        )

    @_api_action
    def pick_save_zip(self, default_name: str = "Mod.zip") -> dict[str, Any]:
        clean_name = Path(str(default_name or "Mod.zip")).name or "Mod.zip"
        if not clean_name.lower().endswith(".zip"):
            clean_name = f"{clean_name}.zip"

        def _wv_pick(win: Any) -> str | None:
            import webview  # type: ignore[import-not-found]

            dialog_type = getattr(webview, "SAVE_DIALOG", 30)
            res = win.create_file_dialog(
                dialog_type,
                save_filename=clean_name,
                file_types=("ZIP архив (*.zip)",),
            )
            if isinstance(res, (list, tuple)) and res:
                return str(res[0])
            if isinstance(res, str) and res:
                return res
            return None

        safe_name = clean_name.replace("'", "''")
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false; StartPosition='Manual'; Location=(New-Object System.Drawing.Point(-32000,-32000)); Size=(New-Object System.Drawing.Size(1,1))}; "
            "$owner.Show(); "
            "$d = New-Object System.Windows.Forms.SaveFileDialog; "
            "$d.Filter = 'ZIP архив (*.zip)|*.zip'; "
            "$d.DefaultExt = 'zip'; "
            "$d.AddExtension = $true; "
            f"$d.FileName = '{safe_name}'; "
            "try { if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.FileName } } finally { $owner.Dispose() }"
        )
        return self._pick_with_fallbacks(
            webview_picker=_wv_pick,
            ps_script=ps_script,
            tk_picker=lambda fd: fd.asksaveasfilename(
                title="Сохранить ZIP-архив мода",
                initialfile=clean_name,
                defaultextension=".zip",
                filetypes=[("ZIP archives", "*.zip")],
            )
            or None,
            unavailable_msg="Системный диалог сохранения файла недоступен — укажите путь к ZIP вручную.",
        )

    @_api_action
    def pick_module_archive(self) -> dict[str, Any]:
        def _wv_pick(win: Any) -> str | None:
            import webview  # type: ignore[import-not-found]

            dialog_type = getattr(webview, "OPEN_DIALOG", 10)
            res = win.create_file_dialog(dialog_type, file_types=("ZIP архив (*.zip)",))
            if isinstance(res, (list, tuple)) and res:
                return str(res[0])
            if isinstance(res, str) and res:
                return res
            return None

        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "Add-Type -AssemblyName System.Drawing; "
            "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost=$true; ShowInTaskbar=$false; StartPosition='Manual'; Location=(New-Object System.Drawing.Point(-32000,-32000)); Size=(New-Object System.Drawing.Size(1,1))}; "
            "$owner.Show(); "
            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
            "$d.Filter = 'ZIP архив (*.zip)|*.zip'; "
            "$d.Title = 'Выберите ZIP-архив релиза модуля Palim'; "
            "try { if ($d.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.FileName } } finally { $owner.Dispose() }"
        )
        return self._pick_with_fallbacks(
            webview_picker=_wv_pick,
            ps_script=ps_script,
            tk_picker=lambda fd: fd.askopenfilename(
                title="Выберите ZIP-архив релиза модуля Palim",
                filetypes=[("ZIP archives", "*.zip")],
            )
            or None,
            unavailable_msg="Системный диалог выбора файла недоступен — укажите путь к архиву вручную.",
        )

    @_api_action
    def prepare_sandbox_preview(
        self,
        game_dir: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opts = options if isinstance(options, dict) else {}
        sandbox_dir = str(opts.get("sandbox_dir") or "").strip() or None
        mode = str(opts.get("mode") or "auto").strip()
        explicit_save_dir = str(opts.get("explicit_save_dir") or "").strip() or None
        module_id = str(opts.get("module_id") or "").strip() or None

        orig = Path(game_dir).expanduser().resolve()
        game_info = inspect_single_game(self.manager, orig)
        chosen_module_id = module_id or game_info.get("module_id")
        client = self.manager.get_client(str(chosen_module_id) if chosen_module_id else None)

        est_args = [
            "estimate",
            "--game-dir",
            str(orig),
            "--game-name",
            str(game_info["name"]),
            "--mode",
            mode,
        ]
        if sandbox_dir:
            est_args.extend(["--sandbox-dir", str(Path(sandbox_dir).expanduser().resolve())])
        elif self.sandbox_root is not None:
            est_args.extend(["--sandbox-root", str(self.sandbox_root)])
        est_res = client.run_json("sandbox", est_args)

        sav_args = ["discover", "--game-dir", str(orig), "--game-name", str(game_info["name"])]
        if explicit_save_dir:
            sav_args.extend(["--save-dir", str(Path(explicit_save_dir).expanduser().resolve())])
        saves = client.run_json("saves", sav_args)

        return {
            "module_id": client.module_id,
            "game": {
                "name": game_info["name"],
                "exe_name": game_info["exe_name"],
                "engine": game_info["engine"],
                "runtime": game_info["runtime"],
                "unity_version": game_info["unity_version"],
                "supported": game_info["supported"],
                "arch": game_info["arch"],
                "warnings": [game_info["reason"]] if game_info.get("reason") else [],
            },
            "footprint": est_res,
            "saves": saves,
            "suggested_mod_name": game_info.get("suggested_mod_name") or "MyMod",
            "dotnet": self._check_sdk_prereq(),
        }

    @_api_action
    def create_draft_wizard(self, payload: dict[str, Any]) -> dict[str, Any]:
        orig_raw = str(payload.get("game_dir") or "").strip()
        if not orig_raw:
            raise ValueError("Не указан путь к папке игры.")
        module_id = str(payload.get("module_id") or "").strip() or None
        mod_name = str(payload.get("mod_name") or "").strip() or None
        sb_raw = str(payload.get("sandbox_dir") or "").strip()
        sb_path = Path(sb_raw) if sb_raw else None
        sb_mode = str(payload.get("sandbox_mode") or "auto").strip()
        save_raw = str(payload.get("save_dir") or "").strip()
        save_path = Path(save_raw) if save_raw else None
        save_mode = str(payload.get("save_mode") or ("fork" if save_path else "none")).strip()
        brief_text = str(payload.get("brief_text") or "")
        run_index = bool(payload.get("run_index", True))

        draft = create_draft(
            Path(orig_raw),
            manager=self.manager,
            module_id=module_id,
            mod_name=mod_name,
            sandbox_dir=sb_path,
            sandbox_root=self.sandbox_root,
            sandbox_mode=sb_mode,
            save_dir=save_path,
            save_mode=save_mode,
            brief_text=brief_text,
            run_index=run_index,
            prepare_env=True,
            drafts_root=self.drafts_root,
        )
        return {"draft": draft}

    @_api_action
    def list_drafts_summary(self) -> dict[str, Any]:
        return {"drafts": list_drafts(drafts_root=self.drafts_root)}

    @_api_action
    def get_draft_details(self, draft_id: str) -> dict[str, Any]:
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        draft_dir = Path(str(draft["draft_dir"]))
        sb_raw = draft.get("sandbox_dir")
        sb_dir = Path(str(sb_raw)) if sb_raw else None
        client = self._module_for_draft(draft)

        running: list[dict[str, Any]] = []
        if sb_dir and sb_dir.is_dir() and client.has_command("sandbox"):
            sb_st = client.run_json("sandbox", ["status", "--sandbox-dir", str(sb_dir)])
            running = list(sb_st.get("running_processes") or [])

        chk_args = ["checks", "--workspace", str(draft_dir)]
        if sb_dir:
            chk_args.extend(["--sandbox-dir", str(sb_dir)])
        pre_export = client.run_json("export", chk_args)
        backup_status = client.run_json("saves", ["status", "--draft-dir", str(draft_dir)])

        enriched_draft = {
            **draft,
            "has_built_dll": bool(pre_export.get("built_dll")),
            "has_log": bool(pre_export.get("log_checked")),
            "has_saves_backup": bool(backup_status.get("has_backup")),
        }
        return {
            "draft": enriched_draft,
            "running_processes": running,
            "pre_export": pre_export,
            "saves_backup": backup_status,
            "providers": detect_all_providers(),
            "dotnet": self._check_sdk_prereq(),
        }

    @_api_action
    def save_draft_brief(
        self,
        draft_id: str,
        brief_text: str,
        provider_id: str | None = None,
    ) -> dict[str, Any]:
        updates: dict[str, Any] = {"brief_text": brief_text}
        if provider_id is not None:
            updates["provider_id"] = provider_id
        draft = update_draft(draft_id, updates, drafts_root=self.drafts_root)
        if provider_id:
            prov = get_provider(provider_id)
            client = self._module_for_draft(draft)
            prov.prepare_workspace(
                Path(str(draft["draft_dir"])),
                brief_text=brief_text,
                draft_meta=draft,
                module_client=client,
            )
        return {"draft": draft}

    @_api_action
    def launch_ai_provider(
        self,
        draft_id: str,
        provider_id: str,
        brief_text: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        draft = update_draft(
            draft_id,
            {"provider_id": provider_id, "brief_text": brief_text},
            drafts_root=self.drafts_root,
        )
        prov = get_provider(provider_id)
        client = self._module_for_draft(draft)
        res = prov.launch(
            Path(str(draft["draft_dir"])),
            brief_text=brief_text,
            draft_meta=draft,
            module_client=client,
            dry_run=dry_run,
        )
        return {"launch": res, "draft": draft}

    @_api_action
    def read_index_llm(self, draft_id: str, query: str = "", max_lines: int = 250) -> dict[str, Any]:
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        index_path = Path(str(draft["draft_dir"])) / "docs" / "game-internals" / "INDEX-LLM.md"
        if not index_path.is_file():
            return {
                "exists": False,
                "content": "",
                "total_lines": 0,
                "matched_lines": 0,
                "path": str(index_path),
            }
        all_lines = index_path.read_text(encoding="utf-8", errors="replace").splitlines()
        q = query.strip().lower()
        matched = [ln for ln in all_lines if q in ln.lower()] if q else all_lines
        shown = matched[: max(1, int(max_lines))]
        return {
            "exists": True,
            "content": "\n".join(shown),
            "total_lines": len(all_lines),
            "matched_lines": len(matched),
            "truncated": len(matched) > len(shown),
            "path": str(index_path),
        }

    @_api_action
    def build_draft_mod(self, draft_id: str, kill_existing: bool = True) -> dict[str, Any]:
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        draft_dir = Path(str(draft["draft_dir"]))
        sb_dir = Path(str(draft["sandbox_dir"]))
        client = self._module_for_draft(draft)
        args = ["--workspace", str(draft_dir), "--game-dir", str(sb_dir)]
        if kill_existing:
            args.append("--kill-existing")
        res = client.run_json("build", args)
        return {"build": res}

    @_api_action
    def launch_draft_game(
        self,
        draft_id: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opts = options if isinstance(options, dict) else {}
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        draft_dir = Path(str(draft["draft_dir"]))
        sb_dir = Path(str(draft["sandbox_dir"]))
        client = self._module_for_draft(draft)

        args = ["--workspace", str(draft_dir), "--sandbox-dir", str(sb_dir), "--kill-existing"]
        token = str(draft.get("devmcp_token") or "").strip()
        devmcp_cfg = client.manifest.get("devmcp") or {}
        if token and devmcp_cfg.get("supportsAuthToken"):
            args.extend(["--token", token])
        spectator = bool(opts.get("spectator", False)) or bool(opts.get("window_size"))
        if spectator:
            args.append("--spectator")
            args.extend(["--window-size", str(opts.get("window_size") or "640x360")])
            args.extend(["--window-pos", str(opts.get("window_pos") or "bottom-right")])
            if opts.get("mute_audio"):
                args.append("--mute-audio")
            if opts.get("interactive", True):
                args.append("--interactive")
        res = client.run_json("launch", args)
        return res

    @_api_action
    def stop_draft_game(self, draft_id: str) -> dict[str, Any]:
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        draft_dir = Path(str(draft["draft_dir"]))
        sb_dir = Path(str(draft["sandbox_dir"]))
        client = self._module_for_draft(draft)
        res = client.run_json("stop", ["--workspace", str(draft_dir), "--sandbox-dir", str(sb_dir)])
        return res

    @_api_action
    def read_draft_log(self, draft_id: str, tail_lines: int = 200) -> dict[str, Any]:
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        draft_dir = Path(str(draft["draft_dir"]))
        sb_dir = Path(str(draft["sandbox_dir"]))
        client = self._module_for_draft(draft)
        return client.run_json(
            "logs",
            ["--workspace", str(draft_dir), "--sandbox-dir", str(sb_dir), "--tail", str(max(1, int(tail_lines)))],
        )

    @_api_action
    def restore_draft_saves(self, draft_id: str) -> dict[str, Any]:
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        draft_dir = Path(str(draft["draft_dir"]))
        sb_dir = Path(str(draft["sandbox_dir"]))
        client = self._module_for_draft(draft)
        res = client.run_json("saves", ["restore", "--draft-dir", str(draft_dir), "--sandbox-dir", str(sb_dir)])
        return {"restore": res}

    @_api_action
    def pre_export_check(self, draft_id: str, description: str = "") -> dict[str, Any]:
        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        client = self._module_for_draft(draft)
        args = ["checks", "--workspace", str(draft["draft_dir"]), "--sandbox-dir", str(draft["sandbox_dir"])]
        if description:
            args.extend(["--description", description])
        report = client.run_json("export", args)
        return {"report": report}

    @_api_action
    def promote_draft(
        self,
        draft_id: str,
        target_dir: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not str(target_dir or "").strip():
            raise ValueError("Не указана папка назначения для проекта.")
        opts = options if isinstance(options, dict) else {}
        description = str(opts.get("description") or "")
        author = str(opts.get("author") or "Mod Author")
        include_license = bool(opts.get("include_license", True))
        overwrite = bool(opts.get("overwrite", False))

        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        client = self._module_for_draft(draft)
        args = [
            "promote",
            "--workspace",
            str(draft["draft_dir"]),
            "--target",
            str(target_dir),
            "--sandbox-dir",
            str(draft["sandbox_dir"]),
            "--author",
            author,
        ]
        if description:
            args.extend(["--description", description])
        if not include_license:
            args.append("--no-license")
        if overwrite:
            args.append("--overwrite")

        res = client.run_json("export", args)
        updated = update_draft(
            draft_id,
            {"status": "promoted", "promoted_dir": res["target_dir"]},
            drafts_root=self.drafts_root,
        )
        return {"promote": res, "draft": updated}

    @_api_action
    def export_draft_zip(
        self,
        draft_id: str,
        output_zip: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not str(output_zip or "").strip():
            raise ValueError("Не указан путь для сохранения ZIP-архива.")
        opts = options if isinstance(options, dict) else {}
        description = str(opts.get("description") or "")
        author = str(opts.get("author") or "Mod Author")
        include_bepinex = bool(opts.get("include_bepinex", False))
        include_source = bool(opts.get("include_source", True))
        include_license = bool(opts.get("include_license", True))

        draft = get_draft(draft_id, drafts_root=self.drafts_root)
        client = self._module_for_draft(draft)
        args = [
            "zip",
            "--workspace",
            str(draft["draft_dir"]),
            "--output",
            str(output_zip),
            "--sandbox-dir",
            str(draft["sandbox_dir"]),
            "--author",
            author,
        ]
        if description:
            args.extend(["--description", description])
        if include_bepinex:
            args.append("--include-bepinex")
        if not include_source:
            args.append("--no-source")
        if not include_license:
            args.append("--no-license")

        res = client.run_json("export", args)
        refreshed = get_draft(draft_id, drafts_root=self.drafts_root)
        return {"export": res, "draft": refreshed}

    @_api_action
    def delete_draft_item(
        self,
        draft_id: str,
        options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        opts = options if isinstance(options, dict) else {}
        restore_saves = bool(opts.get("restore_saves", False))
        kill_running = bool(opts.get("kill_running", False))

        res = delete_draft(
            draft_id,
            manager=self.manager,
            restore_saves=restore_saves,
            kill_running=kill_running,
            delete_sandbox=True,
            drafts_root=self.drafts_root,
        )
        return {"delete": res}

    @_api_action
    def open_path_in_explorer(self, path_str: str) -> dict[str, Any]:
        target = Path(path_str).expanduser().resolve()
        if not target.exists():
            raise FileNotFoundError(f"Путь не найден: {target}")
        if os.name == "nt":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return {"opened": str(target)}
