#!/usr/bin/env python3
"""
Hybrid AI provider adapter layer for Palimpsest.

Supports subscription/OAuth CLI agents (Antigravity `agy`, Claude Code `claude`,
OpenAI Codex `codex`, GitHub Copilot CLI, Cursor CLI) and subscription IDEs
(Antigravity App, Cursor, VS Code), fetching MCP snippets via ModuleCliClient.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hub.mcp_bridge import build_hub_mcp_config_snippet
from hub.module_client import ModuleCliClient, ModuleContractError

BRIEF_FILENAME = "PALIM_BRIEF.md"


@dataclass(frozen=True)
class ProviderInfo:
    provider_id: str
    display_name: str
    kind: str  # "cli" | "ide"
    auth_hint: str
    description: str
    installed: bool
    executable: str | None


def render_brief_markdown(
    workspace_dir: Path,
    brief_text: str = "",
    *,
    draft_meta: dict[str, Any] | None = None,
    module_name: str | None = None,
) -> str:
    """Builds a starter briefing document for the AI agent inside the draft workspace."""
    ws = workspace_dir.expanduser().resolve()
    meta = draft_meta or {}
    game_name = str(meta.get("game_name") or ws.name)
    mod_name = str(meta.get("mod_name") or "MyMod")
    mod_label = module_name or str(meta.get("module_id") or "Palim")

    idea = brief_text.strip() or "Помоги создать и проверить первый мод для этой игры."
    return (
        f"# Брифинг задачи мода ({game_name})\n\n"
        f"- **Проект мода:** `{mod_name}` (`src/`)\n"
        f"- **Модуль движка:** `{mod_label}`\n"
        f"- **База знаний игры:** `docs/game-internals/INDEX-LLM.md`\n"
        f"- **Сборка и тест:** `.\\palim.cmd build --kill-existing` и `.\\palim.cmd test --launch --smoke --check-log`\n\n"
        f"## Что хочет игрок\n\n"
        f"{idea}\n\n"
        f"## Инструкция агенту\n\n"
        f"1. Прочитай `AGENTS.md`, `src/ARCHITECTURE.md` и `docs/game-internals/INDEX-LLM.md`.\n"
        f"2. Реализуй задумку в `src/` согласно контракту модуля, не затрагивая чужие моды.\n"
        f"3. Собери мод через `.\\palim.cmd build --kill-existing` и проверь в песочнице через `.\\palim.cmd test` или живой MCP.\n"
    )


def _fetch_module_mcp_snippet(
    workspace_dir: Path,
    module_client: ModuleCliClient | None,
) -> dict[str, Any] | None:
    if module_client is None or not module_client.has_command("mcp"):
        return None
    try:
        res = module_client.run_json("mcp", ["--workspace", str(workspace_dir), "--print-config"])
    except (ModuleContractError, OSError, ValueError):
        return None
    cfg = res.get("config")
    if isinstance(cfg, dict) and isinstance(cfg.get("mcpServers"), dict):
        return cfg
    return None


def write_workspace_mcp_configs(
    workspace_dir: Path,
    *,
    module_client: ModuleCliClient | None = None,
    mcp_snippet: dict[str, Any] | None = None,
    draft_meta: dict[str, Any] | None = None,
) -> list[Path]:
    """Writes MCP config files (.mcp.json, .cursor/mcp.json, .vscode/mcp.json) using Hub's unified MCP bridge."""
    ws = workspace_dir.expanduser().resolve()
    snippet = mcp_snippet
    if snippet is None:
        meta = draft_meta or {}
        draft_id = str(meta.get("draft_id") or "").strip() or None
        raw_hub = meta.get("hub_root")
        hub_root: Path | None = Path(str(raw_hub)) if raw_hub else None
        if hub_root is None and meta.get("draft_dir"):
            hub_root = Path(str(meta["draft_dir"])).expanduser().resolve().parent.parent
        if draft_id:
            snippet = build_hub_mcp_config_snippet(
                draft_id=draft_id,
                hub_root=hub_root,
                port=int(meta["devmcp_port"]) if isinstance(meta.get("devmcp_port"), int) else None,
            )
        elif module_client is not None:
            snippet = build_hub_mcp_config_snippet(
                module_id=module_client.module_id,
                module_dir=module_client.module_root,
            )
        else:
            snippet = _fetch_module_mcp_snippet(ws, module_client)
    if not snippet:
        return []

    written: list[Path] = []
    mcp_json = ws / ".mcp.json"
    mcp_json.write_text(json.dumps(snippet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    written.append(mcp_json)

    cursor_mcp = ws / ".cursor" / "mcp.json"
    cursor_mcp.parent.mkdir(parents=True, exist_ok=True)
    cursor_mcp.write_text(json.dumps(snippet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    written.append(cursor_mcp)

    servers: dict[str, Any] = {}
    for srv_name, srv_cfg in (snippet.get("mcpServers") or {}).items():
        if isinstance(srv_cfg, dict):
            servers[srv_name] = {
                "type": "stdio",
                "command": srv_cfg.get("command"),
                "args": srv_cfg.get("args", []),
            }
    if servers:
        vscode_mcp = ws / ".vscode" / "mcp.json"
        vscode_mcp.parent.mkdir(parents=True, exist_ok=True)
        vscode_mcp.write_text(json.dumps({"servers": servers}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written.append(vscode_mcp)

    return written


def _find_executable(commands: tuple[str, ...], windows_candidates: tuple[Path, ...] = ()) -> str | None:
    for cmd in commands:
        found = shutil.which(cmd)
        if found:
            return found
    if os.name == "nt":
        for cand in windows_candidates:
            if cand.is_file():
                return str(cand)
    return None


def _windows_local_programs() -> Path:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app).expanduser() if local_app else (Path.home() / "AppData" / "Local")
    return base / "Programs"


class BaseAIProvider(ABC):
    """Unified adapter contract for subscription CLI agents and external IDEs."""

    provider_id: str
    display_name: str
    kind: str
    auth_hint: str
    description: str

    @abstractmethod
    def detect(self) -> ProviderInfo:
        """Detects whether the tool is installed on the current machine."""

    def prepare_workspace(
        self,
        workspace_dir: Path,
        *,
        brief_text: str = "",
        draft_meta: dict[str, Any] | None = None,
        module_client: ModuleCliClient | None = None,
        mcp_snippet: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Generates MCP configs and PALIM_BRIEF.md inside workspace_dir."""
        ws = workspace_dir.expanduser().resolve()
        if not ws.is_dir():
            raise FileNotFoundError(f"Папка проекта мода не найдена: {ws}")
        configs = write_workspace_mcp_configs(
            ws,
            module_client=module_client,
            mcp_snippet=mcp_snippet,
            draft_meta=draft_meta,
        )
        brief_path = ws / BRIEF_FILENAME
        mod_name = str(module_client.manifest.get("name") or "") if module_client is not None else None
        brief_path.write_text(
            render_brief_markdown(ws, brief_text=brief_text, draft_meta=draft_meta, module_name=mod_name),
            encoding="utf-8",
        )
        return {
            "workspace_dir": str(ws),
            "brief_path": str(brief_path),
            "mcp_configs": [str(p) for p in configs],
        }

    @abstractmethod
    def build_launch_command(self, exe_path: str, workspace_dir: Path, brief_text: str = "") -> list[str]:
        """Builds the OS command line to launch this provider on workspace_dir."""

    def launch(
        self,
        workspace_dir: Path,
        *,
        brief_text: str = "",
        draft_meta: dict[str, Any] | None = None,
        module_client: ModuleCliClient | None = None,
        mcp_snippet: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Prepares workspace MCP/brief and launches the provider (or returns command if dry_run=True)."""
        info = self.detect()
        if not info.installed or not info.executable:
            raise FileNotFoundError(
                f"Провайдер '{self.display_name}' не найден на компьютере. "
                f"Установите его или выберите другой инструмент."
            )
        ws = workspace_dir.expanduser().resolve()
        prep = self.prepare_workspace(
            ws,
            brief_text=brief_text,
            draft_meta=draft_meta,
            module_client=module_client,
            mcp_snippet=mcp_snippet,
        )
        cmd = self.build_launch_command(info.executable, ws, brief_text=brief_text)

        pid: int | None = None
        if not dry_run:
            kwargs: dict[str, Any] = {"cwd": str(ws)}
            if os.name == "nt":
                if self.kind == "cli":
                    kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | getattr(
                        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                    )
                else:
                    kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
                    )
                    kwargs["stdin"] = subprocess.DEVNULL
                    kwargs["stdout"] = subprocess.DEVNULL
                    kwargs["stderr"] = subprocess.DEVNULL
                    kwargs["close_fds"] = True
            proc = subprocess.Popen(cmd, **kwargs)
            pid = proc.pid

        out: dict[str, Any] = {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "kind": self.kind,
            "command": cmd,
            "cwd": str(ws),
            "pid": pid,
            "dry_run": dry_run,
            **prep,
        }
        hint = self.get_manual_steps_hint(ws)
        if hint:
            out["manual_steps_hint"] = hint
            out["clipboard_text"] = str(ws)
        return out

    def get_manual_steps_hint(self, workspace_dir: Path) -> str | None:
        return None


class ExecutableProvider(BaseAIProvider):
    """Generic configurable provider backed by PATH commands and optional Windows paths."""

    def __init__(
        self,
        *,
        provider_id: str,
        display_name: str,
        kind: str,
        auth_hint: str,
        description: str,
        commands: tuple[str, ...],
        windows_rel_paths: tuple[str, ...] = (),
        cli_prompt_flag: str | None = None,
        extra_args: tuple[str, ...] = (),
        pass_workspace_args: bool = True,
        manual_steps_template: str | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.display_name = display_name
        self.kind = kind
        self.auth_hint = auth_hint
        self.description = description
        self._commands = commands
        self._windows_rel_paths = windows_rel_paths
        self._cli_prompt_flag = cli_prompt_flag
        self._extra_args = extra_args
        self._pass_workspace_args = pass_workspace_args
        self._manual_steps_template = manual_steps_template

    def get_manual_steps_hint(self, workspace_dir: Path) -> str | None:
        if not self._manual_steps_template:
            return None
        return self._manual_steps_template.replace("{workspace}", str(workspace_dir)).replace(
            "{brief}", BRIEF_FILENAME
        )

    def detect(self) -> ProviderInfo:
        prog = _windows_local_programs()
        win_cands = tuple(prog / rel for rel in self._windows_rel_paths)
        exe = _find_executable(self._commands, win_cands)
        return ProviderInfo(
            provider_id=self.provider_id,
            display_name=self.display_name,
            kind=self.kind,
            auth_hint=self.auth_hint,
            description=self.description,
            installed=exe is not None,
            executable=exe,
        )

    def build_launch_command(self, exe_path: str, workspace_dir: Path, brief_text: str = "") -> list[str]:
        ws = workspace_dir.expanduser().resolve()
        if self.kind == "ide":
            if not self._pass_workspace_args:
                return [exe_path, *self._extra_args]
            return [exe_path, *self._extra_args, str(ws), str(ws / BRIEF_FILENAME)]

        prompt = (
            f"Прочитай файл {BRIEF_FILENAME} и AGENTS.md в текущей папке и помоги реализовать мод. "
            + (f"Задача игрока: {brief_text.strip()}" if brief_text.strip() else "")
        ).strip()
        cmd = [exe_path, *self._extra_args]
        if self._cli_prompt_flag:
            cmd.extend([self._cli_prompt_flag, prompt])
        elif self.provider_id == "claude":
            cmd.append(prompt)
        return cmd


def _build_registry() -> list[BaseAIProvider]:
    return [
        ExecutableProvider(
            provider_id="agy",
            display_name="Antigravity CLI (agy)",
            kind="cli",
            auth_hint="Подписка Google AI Pro / Ultra / Free (без API-ключа)",
            description="Терминальный агент Antigravity со встроенной поддержкой подписки.",
            commands=("agy", "agy.cmd"),
            windows_rel_paths=("Antigravity/bin/agy.cmd",),
            extra_args=("--new-project",),
        ),
        ExecutableProvider(
            provider_id="antigravity_app",
            display_name="Antigravity App (IDE)",
            kind="ide",
            auth_hint="Подписка Google AI Pro / Ultra / Free",
            description="Среда Antigravity 2.0 (путь черновика копируется для New Project -> Add Folder).",
            commands=("antigravity",),
            windows_rel_paths=("Antigravity/Antigravity.exe",),
            pass_workspace_args=False,
            manual_steps_template=(
                "Путь черновика скопирован в буфер. В Antigravity нажмите New Project -> Add Folder -> "
                "вставьте путь ({workspace}) и напишите в чате: Прочитай {brief}."
            ),
        ),
        ExecutableProvider(
            provider_id="claude",
            display_name="Claude Code CLI (claude)",
            kind="cli",
            auth_hint="Подписка Claude Pro / Max (`claude auth login`)",
            description="Нативный агент Claude Code в терминале с автоподключением .mcp.json.",
            commands=("claude", "claude.exe", "claude.cmd"),
        ),
        ExecutableProvider(
            provider_id="codex",
            display_name="OpenAI Codex CLI (codex)",
            kind="cli",
            auth_hint="Подписка ChatGPT Plus / Pro / Free (OAuth)",
            description="Терминальный агент Codex от OpenAI с входом по подписке ChatGPT.",
            commands=("codex", "codex.cmd"),
        ),
        ExecutableProvider(
            provider_id="cursor_ide",
            display_name="Cursor (IDE)",
            kind="ide",
            auth_hint="Подписка Cursor",
            description="IDE Cursor с преднастроенным .cursor/mcp.json и открытым брифингом.",
            commands=("cursor", "cursor.cmd"),
            windows_rel_paths=("cursor/Cursor.exe",),
        ),
        ExecutableProvider(
            provider_id="vscode",
            display_name="VS Code (Copilot / Cline)",
            kind="ide",
            auth_hint="Подписка GitHub Copilot или расширение агента",
            description="Редактор VS Code с готовым .vscode/mcp.json.",
            commands=("code", "code.cmd"),
            windows_rel_paths=("Microsoft VS Code/Code.exe",),
        ),
        ExecutableProvider(
            provider_id="copilot",
            display_name="GitHub Copilot CLI",
            kind="cli",
            auth_hint="Подписка GitHub Copilot",
            description="Консольный агент GitHub Copilot CLI.",
            commands=("copilot", "copilot.cmd"),
        ),
        ExecutableProvider(
            provider_id="cursor_cli",
            display_name="Cursor CLI (agent)",
            kind="cli",
            auth_hint="Подписка Cursor",
            description="Консольный агент Cursor (`agent`).",
            commands=("agent", "agent.cmd"),
        ),
    ]


def detect_all_providers() -> list[dict[str, Any]]:
    """Returns detection metadata for all supported subscription CLI and IDE providers."""
    out: list[dict[str, Any]] = []
    for prov in _build_registry():
        info = prov.detect()
        out.append(
            {
                "provider_id": info.provider_id,
                "display_name": info.display_name,
                "kind": info.kind,
                "auth_hint": info.auth_hint,
                "description": info.description,
                "installed": info.installed,
                "executable": info.executable,
            }
        )
    out.sort(key=lambda item: (not item["installed"], item["kind"] != "cli", item["display_name"]))
    return out


def get_provider(provider_id: str) -> BaseAIProvider:
    """Looks up a provider adapter by provider_id."""
    key = provider_id.strip().lower()
    for prov in _build_registry():
        if prov.provider_id == key:
            return prov
    raise KeyError(f"Неизвестный ИИ-провайдер: '{provider_id}'")
