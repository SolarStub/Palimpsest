#!/usr/bin/env python3
"""Module registry and local dev-override manager for Palimpsest."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from hub import HUB_VERSION, SUPPORTED_CONTRACT_MAJOR
from hub.fs_utils import compute_sha256, default_hub_data_root, parse_semver, rmtree_safe, safe_extract_zip
from hub.module_client import MANIFEST_FILENAME, ModuleCliClient, ModuleContractError, load_module_manifest

HUB_CONFIG_FILENAME = "hub.json"
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_MODULE_CATALOG: tuple[dict[str, str], ...] = (
    {
        "id": "palim-unity",
        "name": "Palim: Unity",
        "description": "Autonomous Unity Mono + BepInEx 5 modding module (sandbox, indexing, C# scaffolding, Palim.DevMcp).",
        "repo": "SolarStub/palim-unity",
        "assetPrefix": "palim-unity-",
    },
)


class ModuleManager:
    """Manages installed Palim modules and dev-override directories."""

    def __init__(
        self,
        *,
        hub_root: Path | None = None,
        repo_root: Path | None = None,
        auto_discover_siblings: bool = True,
    ) -> None:
        self.hub_root = (hub_root or default_hub_data_root()).expanduser().resolve()
        self.modules_dir = self.hub_root / "modules"
        self.config_path = self.hub_root / HUB_CONFIG_FILENAME
        self.repo_root = (repo_root or Path(__file__).resolve().parents[1]).resolve()
        self.auto_discover_siblings = auto_discover_siblings

    def _load_config(self) -> dict[str, Any]:
        if not self.config_path.is_file():
            return {"dev_overrides": {}}
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            return {"dev_overrides": {}}
        if not isinstance(raw, dict):
            return {"dev_overrides": {}}
        overrides = raw.get("dev_overrides")
        if not isinstance(overrides, dict):
            raw["dev_overrides"] = {}
        return raw

    def _save_config(self, cfg: dict[str, Any]) -> None:
        self.hub_root.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)

    def _installed_module_dirs(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        if not self.modules_dir.is_dir():
            return out
        for entry in sorted(self.modules_dir.iterdir()):
            if entry.is_dir() and (entry / MANIFEST_FILENAME).is_file():
                try:
                    manifest = load_module_manifest(entry / MANIFEST_FILENAME)
                except (OSError, ValueError):
                    continue
                out[str(manifest["id"])] = entry.resolve()
        return out

    def _sibling_module_dirs(self) -> dict[str, Path]:
        if not self.auto_discover_siblings:
            return {}
        out: dict[str, Path] = {}
        parent = self.repo_root.parent
        if not parent.is_dir():
            return out
        for entry in sorted(parent.glob("palim-*")):
            cand = entry.resolve()
            if cand.is_dir() and (cand / MANIFEST_FILENAME).is_file():
                try:
                    manifest = load_module_manifest(cand / MANIFEST_FILENAME)
                except (OSError, ValueError):
                    continue
                mod_id = str(manifest["id"])
                out.setdefault(mod_id, cand)
        return out

    def resolve_modules(self) -> dict[str, dict[str, Any]]:
        """Resolves active module entries keyed by module_id with priority: env > dev_override > installed > sibling."""
        resolved: dict[str, dict[str, Any]] = {}
        installed = self._installed_module_dirs()
        cfg = self._load_config()
        overrides: dict[str, str] = {
            str(k): str(v) for k, v in (cfg.get("dev_overrides") or {}).items() if isinstance(v, str) and v.strip()
        }

        for mod_id, mod_path in installed.items():
            manifest = load_module_manifest(mod_path / MANIFEST_FILENAME)
            resolved[mod_id] = {
                "id": mod_id,
                "module_root": mod_path,
                "source": "installed",
                "manifest": manifest,
                "installed_root": mod_path,
                "dev_override_root": None,
            }

        for mod_id, raw_path in overrides.items():
            cand = Path(raw_path).expanduser().resolve()
            if not (cand / MANIFEST_FILENAME).is_file():
                continue
            try:
                manifest = load_module_manifest(cand / MANIFEST_FILENAME)
            except (OSError, ValueError):
                continue
            actual_id = str(manifest["id"])
            prev_installed = resolved.get(actual_id, {}).get("installed_root")
            resolved[actual_id] = {
                "id": actual_id,
                "module_root": cand,
                "source": "dev_override",
                "manifest": manifest,
                "installed_root": prev_installed,
                "dev_override_root": cand,
            }

        env_mod = os.environ.get("PALIM_MODULE_DIR", "").strip()
        if env_mod:
            cand = Path(env_mod).expanduser().resolve()
            if (cand / MANIFEST_FILENAME).is_file():
                manifest = load_module_manifest(cand / MANIFEST_FILENAME)
                mod_id = str(manifest["id"])
                prev_installed = resolved.get(mod_id, {}).get("installed_root")
                resolved[mod_id] = {
                    "id": mod_id,
                    "module_root": cand,
                    "source": "env",
                    "manifest": manifest,
                    "installed_root": prev_installed,
                    "dev_override_root": cand,
                }

        for mod_id, cand in self._sibling_module_dirs().items():
            if mod_id in resolved:
                continue
            manifest = load_module_manifest(cand / MANIFEST_FILENAME)
            resolved[mod_id] = {
                "id": mod_id,
                "module_root": cand,
                "source": "dev_override",
                "manifest": manifest,
                "installed_root": None,
                "dev_override_root": cand,
            }

        return resolved

    def list_modules(self) -> list[dict[str, Any]]:
        """Returns UI-ready summaries of all active modules."""
        entries = self.resolve_modules()
        items: list[dict[str, Any]] = []
        for mod_id in sorted(entries):
            entry = entries[mod_id]
            m = entry["manifest"]
            items.append(
                {
                    **m,
                    "source": entry["source"],
                    "module_root": str(entry["module_root"]),
                    "installed_root": str(entry["installed_root"]) if entry["installed_root"] else None,
                    "dev_override_root": str(entry["dev_override_root"]) if entry["dev_override_root"] else None,
                }
            )
        return items

    def get_client(self, module_id: str | None = None) -> ModuleCliClient:
        """Returns a ModuleCliClient for module_id (or the sole active module if omitted)."""
        entries = self.resolve_modules()
        if not entries:
            raise FileNotFoundError(
                "Не найден ни один модуль Palim. Подключите папку модуля (dev-override) или установите релиз модуля."
            )
        if module_id is None:
            if len(entries) == 1:
                only = next(iter(entries.values()))
                return ModuleCliClient(only["module_root"])
            if "palim-unity" in entries:
                return ModuleCliClient(entries["palim-unity"]["module_root"])
            raise ValueError("Доступно несколько модулей; укажите module_id явно.")
        if module_id not in entries:
            raise KeyError(f"Модуль '{module_id}' не зарегистрирован в Palimpsest.")
        return ModuleCliClient(entries[module_id]["module_root"])

    def get_clients(self) -> list[ModuleCliClient]:
        entries = self.resolve_modules()
        return [ModuleCliClient(entries[k]["module_root"]) for k in sorted(entries)]

    def set_dev_override(self, module_dir: Path) -> dict[str, Any]:
        """Registers a local module directory as a persisted dev-override."""
        cand = module_dir.expanduser().resolve()
        manifest = load_module_manifest(cand / MANIFEST_FILENAME)
        ep_script = (cand / str(manifest["entrypoint"]["script"])).resolve()
        if not ep_script.is_relative_to(cand):
            raise ValueError(f"Точка входа модуля выходит за пределы каталога модуля: {ep_script}")
        if not ep_script.is_file():
            raise FileNotFoundError(f"Точка входа модуля не найдена: {ep_script}")

        mod_id = str(manifest["id"])
        cfg = self._load_config()
        overrides = dict(cfg.get("dev_overrides") or {})
        overrides[mod_id] = str(cand)
        cfg["dev_overrides"] = overrides
        self._save_config(cfg)
        return self.list_module_entry(mod_id)

    def clear_dev_override(self, module_id: str) -> dict[str, Any]:
        """Removes persisted dev-override for module_id."""
        cfg = self._load_config()
        overrides = dict(cfg.get("dev_overrides") or {})
        removed = overrides.pop(module_id, None)
        cfg["dev_overrides"] = overrides
        self._save_config(cfg)
        return {"module_id": module_id, "cleared": removed is not None}

    def get_default_provider(self) -> str | None:
        """Returns the user's preferred AI provider_id stored in hub.json, if any."""
        cfg = self._load_config()
        val = cfg.get("default_provider_id")
        return str(val).strip() if isinstance(val, str) and val.strip() else None

    def set_default_provider(self, provider_id: str | None) -> str | None:
        """Persists (or clears) the user's preferred AI provider_id in hub.json."""
        cfg = self._load_config()
        clean = str(provider_id).strip() if isinstance(provider_id, str) and provider_id.strip() else None
        if clean is None:
            cfg.pop("default_provider_id", None)
        else:
            cfg["default_provider_id"] = clean
        self._save_config(cfg)
        return clean

    def list_catalog_modules(self) -> list[dict[str, Any]]:
        """Returns known module catalog entries annotated with current installation status."""
        active = {str(m["id"]): m for m in self.list_modules()}
        out: list[dict[str, Any]] = []
        for item in DEFAULT_MODULE_CATALOG:
            mod_id = item["id"]
            cur = active.get(mod_id)
            out.append(
                {
                    **item,
                    "installed": cur is not None,
                    "current_version": cur.get("version") if cur else None,
                    "source": cur.get("source") if cur else None,
                }
            )
        return out

    def _iter_module_drafts(self, module_id: str, drafts_root: Path | None = None) -> list[dict[str, Any]]:
        d_root = (drafts_root or (self.hub_root / "drafts")).expanduser().resolve()
        if not d_root.is_dir():
            return []
        matches: list[dict[str, Any]] = []
        for entry in sorted(d_root.iterdir()):
            meta_path = entry / "draft.json"
            if not entry.is_dir() or not meta_path.is_file():
                continue
            try:
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict) and str(raw.get("module_id") or "") == module_id:
                matches.append({"draft_dir": entry, **raw})
        return matches

    def _ensure_no_running_drafts_for_module(
        self,
        module_id: str,
        *,
        drafts_root: Path | None = None,
        kill_running: bool = False,
    ) -> None:
        drafts = self._iter_module_drafts(module_id, drafts_root=drafts_root)
        if not drafts:
            return
        try:
            client = self.get_client(module_id)
        except (FileNotFoundError, KeyError, ValueError):
            return
        if not client.has_command("sandbox"):
            return

        for d in drafts:
            sb_raw = d.get("sandbox_dir")
            if not sb_raw:
                continue
            sb_dir = Path(str(sb_raw)).expanduser().resolve()
            if not sb_dir.is_dir():
                continue
            try:
                st = client.run_json("sandbox", ["status", "--sandbox-dir", str(sb_dir)])
            except (ModuleContractError, OSError, ValueError):
                continue
            running = st.get("running_processes") or []
            if not running:
                continue
            if kill_running and client.has_command("stop"):
                client.run_json("stop", ["--workspace", str(d["draft_dir"]), "--sandbox-dir", str(sb_dir)])
                continue
            names = ", ".join(f"{p.get('name', '?')} (PID {p.get('pid', '?')})" for p in running)
            raise RuntimeError(
                f"Невозможно обновить модуль '{module_id}': запущена игра ({names}) "
                f"в черновике '{d.get('draft_id', d['draft_dir'].name)}'. Остановите игру и повторите."
            )

    def _atomic_install_validated_dir(
        self,
        src: Path,
        *,
        overwrite: bool = True,
        drafts_root: Path | None = None,
        check_running: bool = True,
        kill_running: bool = False,
    ) -> dict[str, Any]:
        src = src.expanduser().resolve()
        manifest = load_module_manifest(src / MANIFEST_FILENAME)
        ep_script = (src / str(manifest["entrypoint"]["script"])).resolve()
        if not ep_script.is_relative_to(src):
            raise ValueError(f"Точка входа модуля выходит за пределы каталога модуля: {ep_script}")
        if not ep_script.is_file():
            raise FileNotFoundError(f"Точка входа модуля не найдена: {ep_script}")

        mod_id = str(manifest["id"])
        self.modules_dir.mkdir(parents=True, exist_ok=True)
        target_dir = (self.modules_dir / mod_id).resolve()
        if not target_dir.is_relative_to(self.modules_dir):
            raise ValueError(f"Некорректный идентификатор модуля: {mod_id}")
        if target_dir.exists() and not overwrite:
            raise FileExistsError(f"Модуль '{mod_id}' уже установлен в {target_dir}")

        if check_running and target_dir.exists():
            self._ensure_no_running_drafts_for_module(mod_id, drafts_root=drafts_root, kill_running=kill_running)

        stage_dir = Path(tempfile.mkdtemp(prefix=f".stage_{mod_id}_", dir=str(self.modules_dir)))
        backup_dir: Path | None = None
        try:
            staged_mod = stage_dir / mod_id
            shutil.copytree(src, staged_mod, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            if target_dir.exists():
                backup_dir = stage_dir / f"{mod_id}.backup"
                shutil.move(str(target_dir), str(backup_dir))
            try:
                shutil.move(str(staged_mod), str(target_dir))
            except Exception:
                if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
                    shutil.move(str(backup_dir), str(target_dir))
                raise
        finally:
            if stage_dir.exists():
                rmtree_safe(stage_dir)

        return {
            "installed": True,
            "id": mod_id,
            "version": manifest["version"],
            "install_dir": str(target_dir),
        }

    def install_module_from_dir(
        self,
        source_dir: Path,
        *,
        overwrite: bool = True,
        drafts_root: Path | None = None,
        kill_running: bool = False,
    ) -> dict[str, Any]:
        """Installs an unpacked release module directory into %LOCALAPPDATA%/Palimpsest/modules/<id>/."""
        src = source_dir.expanduser().resolve()
        return self._atomic_install_validated_dir(
            src,
            overwrite=overwrite,
            drafts_root=drafts_root,
            check_running=True,
            kill_running=kill_running,
        )

    def install_module_from_archive(
        self,
        archive_path: Path,
        *,
        expected_sha256: str | None = None,
        overwrite: bool = True,
        drafts_root: Path | None = None,
        kill_running: bool = False,
    ) -> dict[str, Any]:
        """Verifies optional SHA-256, safely extracts a module ZIP, and atomically installs it."""
        resolved_zip = archive_path.expanduser().resolve()
        if not resolved_zip.is_file():
            raise FileNotFoundError(f"Архив модуля не найден: {resolved_zip}")

        actual_sha = compute_sha256(resolved_zip)
        if expected_sha256:
            norm_expected = expected_sha256.strip().lower().removeprefix("sha256:")
            if actual_sha != norm_expected:
                raise ValueError(
                    f"Контрольная сумма архива {resolved_zip.name} не совпадает: "
                    f"получено {actual_sha}, ожидалось {norm_expected}."
                )

        with tempfile.TemporaryDirectory(prefix="palim_mod_zip_") as tmp_dir:
            extract_root = Path(tmp_dir) / "extracted"
            safe_extract_zip(resolved_zip, extract_root, label="архиве модуля")
            if (extract_root / MANIFEST_FILENAME).is_file():
                mod_root = extract_root
            else:
                subdirs = [p for p in extract_root.iterdir() if p.is_dir()]
                if len(subdirs) == 1 and (subdirs[0] / MANIFEST_FILENAME).is_file():
                    mod_root = subdirs[0]
                else:
                    raise FileNotFoundError(
                        f"В архиве {resolved_zip.name} не найден манифест {MANIFEST_FILENAME}."
                    )
            res = self._atomic_install_validated_dir(
                mod_root,
                overwrite=overwrite,
                drafts_root=drafts_root,
                check_running=True,
                kill_running=kill_running,
            )
        return {**res, "sha256": actual_sha, "archive_path": str(resolved_zip)}

    def _fetch_github_release_info(
        self,
        module_id: str,
        repo: str,
        asset_prefix: str,
        *,
        current_ver: str | None = None,
        release_data: dict[str, Any] | None = None,
        opener: Callable[..., Any] | None = None,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        """Fetches GitHub Releases metadata and resolves ZIP + SHA-256 asset info."""
        clean_repo = str(repo or "").strip()
        if not _GITHUB_REPO_RE.fullmatch(clean_repo):
            raise ValueError(f"Некорректный формат GitHub-репозитория: '{repo}'.")

        if release_data is None:
            api_url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
            req = urllib.request.Request(
                api_url,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "Palimpsest/1.0"},
            )
            open_fn = opener or urllib.request.urlopen
            try:
                with open_fn(req, timeout=timeout_sec) as resp:
                    release_data = json.loads(resp.read().decode("utf-8", errors="replace"))
            except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Не удалось получить релиз для {module_id} ({clean_repo}): {exc}") from exc

        if not isinstance(release_data, dict):
            raise ValueError(f"Некорректный ответ GitHub Releases для {clean_repo}: ожидался JSON-объект.")

        tag_raw = str(release_data.get("tag_name") or "").strip()
        latest_ver = tag_raw.lstrip("vV")
        if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?", latest_ver):
            raise ValueError(f"Некорректный тег релиза '{tag_raw}' в {clean_repo}.")

        assets = release_data.get("assets") if isinstance(release_data.get("assets"), list) else []
        zip_asset = next(
            (
                a
                for a in assets
                if isinstance(a, dict)
                and str(a.get("name") or "").startswith(asset_prefix)
                and str(a.get("name") or "").endswith(".zip")
            ),
            None,
        )
        if zip_asset is None:
            zip_asset = next(
                (a for a in assets if isinstance(a, dict) and str(a.get("name") or "").endswith(".zip")),
                None,
            )

        raw_asset_name = str(zip_asset.get("name") or "").strip() if zip_asset else ""
        asset_name: str | None = None
        if raw_asset_name:
            if "/" in raw_asset_name or "\\" in raw_asset_name or ".." in raw_asset_name:
                raise ValueError(f"Некорректное имя файла ассета релиза: '{raw_asset_name}'.")
            asset_name = Path(raw_asset_name).name

        download_url = str(zip_asset.get("browser_download_url") or "").strip() if zip_asset else None
        if download_url and not download_url.startswith("https://"):
            raise ValueError(f"Небезопасный URL загрузки ассета (ожидается https://): {download_url}")

        digest_raw = str(zip_asset.get("digest") or "") if zip_asset else ""
        asset_sha = digest_raw.removeprefix("sha256:").strip().lower() if digest_raw.startswith("sha256:") else None

        sha_asset = (
            next(
                (
                    a
                    for a in assets
                    if isinstance(a, dict) and str(a.get("name") or "").strip() == f"{asset_name}.sha256"
                ),
                None,
            )
            if asset_name
            else None
        )
        sha256_url = str(sha_asset.get("browser_download_url") or "").strip() if sha_asset else None
        if sha256_url and not sha256_url.startswith("https://"):
            raise ValueError(f"Небезопасный URL контрольной суммы (ожидается https://): {sha256_url}")

        update_available = bool(download_url) and (
            current_ver is None or parse_semver(latest_ver) > parse_semver(current_ver)
        )
        return {
            "id": module_id,
            "repo": clean_repo,
            "current_version": current_ver,
            "latest_version": latest_ver,
            "update_available": update_available,
            "asset_name": asset_name,
            "download_url": download_url,
            "sha256": asset_sha,
            "sha256_url": sha256_url,
            "release_url": release_data.get("html_url"),
        }

    def _download_and_install_release(
        self,
        info: dict[str, Any],
        *,
        drafts_root: Path | None = None,
        expected_sha256: str | None = None,
        opener: Callable[..., Any] | None = None,
        sync_drafts: bool = True,
        kill_running: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        """Downloads, SHA-256-verifies, and atomically installs a resolved release archive."""
        download_url = str(info.get("download_url") or "").strip()
        if not download_url:
            raise ValueError(f"В релизе {info['latest_version']} отсутствует ZIP-архив модуля.")
        if not download_url.startswith("https://"):
            raise ValueError(f"Небезопасный URL загрузки архива (ожидается https://): {download_url}")

        module_id = str(info["id"])
        open_fn = opener or urllib.request.urlopen
        resolved_sha = (expected_sha256 or info.get("sha256") or "").strip().lower() or None
        if resolved_sha is None and info.get("sha256_url"):
            sha_url = str(info["sha256_url"]).strip()
            if not sha_url.startswith("https://"):
                raise ValueError(f"Небезопасный URL контрольной суммы (ожидается https://): {sha_url}")
            req_sha = urllib.request.Request(sha_url, headers={"User-Agent": "Palimpsest/1.0"})
            try:
                with open_fn(req_sha, timeout=30.0) as resp_sha:
                    sha_text = resp_sha.read().decode("utf-8", errors="replace").strip()
            except (urllib.error.URLError, OSError) as exc:
                raise RuntimeError(f"Не удалось скачать контрольную сумму ({sha_url}): {exc}") from exc
            cand_sha = sha_text.split()[0].strip().lower() if sha_text else ""
            if not _SHA256_HEX_RE.fullmatch(cand_sha):
                raise ValueError(f"Некорректный или пустой файл контрольной суммы ({sha_url}).")
            resolved_sha = cand_sha

        raw_name = str(info.get("asset_name") or f"{module_id}.zip").strip()
        safe_name = Path(raw_name).name
        if not safe_name or safe_name in {".", ".."} or safe_name != raw_name:
            raise ValueError(f"Некорректное имя файла архива: '{raw_name}'.")

        with tempfile.TemporaryDirectory(prefix="palim_mod_dl_") as tmp_dir:
            tmp_root = Path(tmp_dir).resolve()
            zip_path = (tmp_root / safe_name).resolve()
            if not zip_path.is_relative_to(tmp_root):
                raise ValueError(f"Некорректный путь временного архива: '{zip_path}'.")
            part_path = Path(f"{zip_path}.part")
            req = urllib.request.Request(download_url, headers={"User-Agent": "Palimpsest/1.0"})
            try:
                with open_fn(req, timeout=timeout_sec) as resp, part_path.open("wb") as out_fh:
                    shutil.copyfileobj(resp, out_fh)
            except (urllib.error.URLError, OSError) as exc:
                part_path.unlink(missing_ok=True)
                raise RuntimeError(f"Не удалось скачать модуль ({download_url}): {exc}") from exc
            part_path.replace(zip_path)

            inst_res = self.install_module_from_archive(
                zip_path,
                expected_sha256=resolved_sha,
                overwrite=True,
                drafts_root=drafts_root,
                kill_running=kill_running,
            )

        actual_id = str(inst_res["id"])
        synced = self.sync_module_drafts(actual_id, drafts_root=drafts_root) if sync_drafts else []
        return {
            **info,
            **inst_res,
            "synced_drafts": synced,
        }

    def check_module_update(
        self,
        module_id: str,
        *,
        release_data: dict[str, Any] | None = None,
        opener: Callable[..., Any] | None = None,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        """Checks GitHub Releases for a newer compatible version of module_id."""
        entry = self.list_module_entry(module_id)
        upd = entry.get("update")
        if not isinstance(upd, dict) or upd.get("provider") != "github" or not upd.get("repo"):
            raise ValueError(f"Модуль '{module_id}' не содержит настроек автообновления (update.repo).")

        repo = str(upd["repo"]).strip()
        asset_prefix = str(upd.get("assetPrefix") or f"{module_id}-").strip()
        current_ver = str(entry["version"])
        info = self._fetch_github_release_info(
            module_id,
            repo,
            asset_prefix,
            current_ver=current_ver,
            release_data=release_data,
            opener=opener,
            timeout_sec=timeout_sec,
        )
        return {**info, "source": entry.get("source")}

    def install_module_from_release(
        self,
        module_id: str,
        *,
        repo: str | None = None,
        asset_prefix: str | None = None,
        drafts_root: Path | None = None,
        expected_sha256: str | None = None,
        release_data: dict[str, Any] | None = None,
        opener: Callable[..., Any] | None = None,
        sync_drafts: bool = True,
        kill_running: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        """Downloads and installs a module from GitHub Releases even on a clean environment."""
        catalog_entry = next((c for c in DEFAULT_MODULE_CATALOG if c["id"] == module_id), None)
        resolved_repo = (repo or (catalog_entry["repo"] if catalog_entry else "")).strip()
        if not resolved_repo:
            raise ValueError(f"Неизвестный репозиторий для модуля '{module_id}'.")
        resolved_prefix = (
            asset_prefix or (catalog_entry.get("assetPrefix") if catalog_entry else None) or f"{module_id}-"
        ).strip()

        info = self._fetch_github_release_info(
            module_id,
            resolved_repo,
            resolved_prefix,
            current_ver=None,
            release_data=release_data,
            opener=opener,
            timeout_sec=min(timeout_sec, 30.0),
        )
        return self._download_and_install_release(
            info,
            drafts_root=drafts_root,
            expected_sha256=expected_sha256,
            opener=opener,
            sync_drafts=sync_drafts,
            kill_running=kill_running,
            timeout_sec=timeout_sec,
        )

    def sync_module_drafts(self, module_id: str, *, drafts_root: Path | None = None) -> list[dict[str, Any]]:
        """Refreshes Zone 2 runtime binaries across idle drafts belonging to module_id."""
        client = self.get_client(module_id)
        if not client.has_command("sync"):
            return []
        results: list[dict[str, Any]] = []
        for d in self._iter_module_drafts(module_id, drafts_root=drafts_root):
            draft_dir = d["draft_dir"]
            sb_raw = d.get("sandbox_dir")
            if not sb_raw or not (draft_dir / "palim.profile.yaml").is_file():
                continue
            sb_dir = Path(str(sb_raw)).expanduser().resolve()
            if not sb_dir.is_dir():
                continue
            args = ["--workspace", str(draft_dir), "--game-dir", str(sb_dir), "--runtime"]
            tok = str(d.get("devmcp_token") or "").strip()
            if tok:
                args.extend(["--token", tok])
            try:
                sync_res = client.run_json("sync", args)
                results.append({"draft_id": d.get("draft_id"), "ok": True, **sync_res})
            except (ModuleContractError, OSError, ValueError) as exc:
                results.append({"draft_id": d.get("draft_id"), "ok": False, "error": str(exc)})
        return results

    def update_module_from_release(
        self,
        module_id: str,
        *,
        drafts_root: Path | None = None,
        expected_sha256: str | None = None,
        release_data: dict[str, Any] | None = None,
        opener: Callable[..., Any] | None = None,
        sync_drafts: bool = True,
        kill_running: bool = False,
        timeout_sec: float = 120.0,
    ) -> dict[str, Any]:
        """Downloads, SHA-256-verifies, atomically installs latest module release, and syncs Zone 2 drafts."""
        self._ensure_no_running_drafts_for_module(module_id, drafts_root=drafts_root, kill_running=kill_running)
        info = self.check_module_update(module_id, release_data=release_data, opener=opener)
        if not info["update_available"]:
            return {"updated": False, **info, "synced_drafts": []}
        res = self._download_and_install_release(
            info,
            drafts_root=drafts_root,
            expected_sha256=expected_sha256,
            opener=opener,
            sync_drafts=sync_drafts,
            kill_running=kill_running,
            timeout_sec=timeout_sec,
        )
        return {"updated": True, **res}

    def check_compatibility(self, *, run_doctor: bool = True) -> dict[str, Any]:
        """Verifies Hub/Python/module contract compatibility and optional module doctor checks."""
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        py_ok = sys.version_info >= (3, 10)
        issues: list[str] = []
        if not py_ok:
            issues.append(f"Требуется Python >= 3.10 (текущий: {py_ver}).")

        mod_reports: list[dict[str, Any]] = []
        for entry in self.list_modules():
            mod_id = str(entry["id"])
            reqs = entry.get("requirements") if isinstance(entry.get("requirements"), dict) else {}
            py_min = str(reqs.get("pythonMin") or "3.10")
            py_min_tuple = tuple(int(x) for x in py_min.split(".")[:2]) if re.fullmatch(r"\d+\.\d+", py_min) else (3, 10)
            mod_py_ok = sys.version_info[:2] >= py_min_tuple
            contract_ver = str(entry.get("contractVersion") or "")
            contract_major = int(contract_ver.split(".")[0]) if contract_ver.split(".")[0].isdigit() else 0
            contract_ok = contract_major == SUPPORTED_CONTRACT_MAJOR
            hub_min_ok = parse_semver(str(entry.get("minHubVersion") or "0.0.0")) <= parse_semver(HUB_VERSION)

            doctor_res: dict[str, Any] | None = None
            doctor_ok = True
            dotnet_min = str(reqs.get("dotnetSdkMin") or "").strip()
            dotnet_ok = True
            if run_doctor:
                try:
                    client = self.get_client(mod_id)
                    if client.has_command("doctor"):
                        doctor_res = client.doctor()
                        verdict = str(doctor_res.get("verdict") or "").upper()
                        checks = doctor_res.get("checks") if isinstance(doctor_res.get("checks"), list) else []
                        non_target_fails = [
                            c
                            for c in checks
                            if isinstance(c, dict)
                            and str(c.get("status") or "").lower() == "fail"
                            and str(c.get("name") or "") != "target_input"
                        ]
                        doctor_ok = bool(doctor_res.get("ok", True)) and verdict != "FAIL" and not non_target_fails
                        for chk in checks:
                            if isinstance(chk, dict) and chk.get("name") == "dotnet_sdk":
                                if str(chk.get("status") or "").lower() == "fail":
                                    dotnet_ok = False
                    if dotnet_min and client.has_command("prereqs"):
                        prereq_res = client.run_json("prereqs")
                        sdk_info = prereq_res.get("dotnet_sdk")
                        if isinstance(sdk_info, dict):
                            dotnet_ok = dotnet_ok and bool(sdk_info.get("meets_requirement", False))
                            sdk_ver = str(sdk_info.get("version") or "").strip()
                            if dotnet_ok and sdk_ver and re.fullmatch(r"\d+\.\d+", dotnet_min):
                                req_tuple = tuple(int(x) for x in dotnet_min.split("."))
                                ver_nums = [int(x) for x in re.findall(r"\d+", sdk_ver)[:2]]
                                if len(ver_nums) >= 2 and tuple(ver_nums[:2]) < req_tuple:
                                    dotnet_ok = False
                except (ModuleContractError, OSError, ValueError) as exc:
                    doctor_ok = False
                    doctor_res = {"ok": False, "error": str(exc)}

            mod_ok = mod_py_ok and contract_ok and hub_min_ok and doctor_ok and dotnet_ok
            if not mod_ok:
                issues.append(f"Модуль '{mod_id}' сообщил о несовместимости или проблемах окружения.")
            mod_reports.append(
                {
                    "id": mod_id,
                    "name": entry.get("name"),
                    "version": entry.get("version"),
                    "source": entry.get("source"),
                    "contract_ok": contract_ok,
                    "hub_min_ok": hub_min_ok,
                    "python_ok": mod_py_ok,
                    "dotnet_ok": dotnet_ok,
                    "doctor_ok": doctor_ok,
                    "doctor": doctor_res,
                    "ok": mod_ok,
                }
            )

        if not mod_reports:
            issues.append("Не установлен ни один движковый модуль Palim.")

        return {
            "hub_version": HUB_VERSION,
            "contract_major": SUPPORTED_CONTRACT_MAJOR,
            "python_version": py_ver,
            "python_ok": py_ok,
            "modules": mod_reports,
            "issues": issues,
            "ok": py_ok and bool(mod_reports) and all(m["ok"] for m in mod_reports),
        }

    def list_module_entry(self, module_id: str) -> dict[str, Any]:
        for item in self.list_modules():
            if item["id"] == module_id:
                return item
        raise KeyError(f"Модуль '{module_id}' не найден.")
