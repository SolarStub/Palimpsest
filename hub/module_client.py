#!/usr/bin/env python3
"""Hub-side manifest validator and CLI+JSON client for autonomous Palim modules."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from hub import HUB_VERSION, SUPPORTED_CONTRACT_MAJOR
from hub.fs_utils import parse_semver

MANIFEST_FILENAME = "palim-module.json"
REQUIRED_MANIFEST_KEYS = (
    "id",
    "name",
    "version",
    "contractVersion",
    "minHubVersion",
    "engine",
    "toolPrefix",
    "entrypoint",
    "commands",
    "devmcp",
    "supportedRuntimes",
)
VALID_COMMANDS = frozenset(
    {
        "version",
        "detect",
        "doctor",
        "prereqs",
        "sandbox",
        "saves",
        "init",
        "index",
        "build",
        "test",
        "launch",
        "stop",
        "logs",
        "mcp",
        "export",
        "sync",
    }
)
_ID_RE = re.compile(r"^palim-[a-z0-9-]+$")
_ENGINE_RE = re.compile(r"^[a-z0-9-]+$")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?$")
_CONTRACT_RE = re.compile(r"^(\d+)\.(\d+)$")
_PREFIX_RE = re.compile(r"^[a-z0-9]+_$")


class ModuleContractError(RuntimeError):
    """Raised when a Palim module CLI fails or violates the JSON contract."""

    def __init__(self, message: str, *, code: str = "CONTRACT_ERROR", payload: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.payload = payload


def validate_module_manifest(data: Any) -> list[str]:
    """Validates a parsed palim-module.json dict and Hub version compatibility."""
    if not isinstance(data, dict):
        return ["Manifest root must be a JSON object."]

    errors: list[str] = []
    for key in REQUIRED_MANIFEST_KEYS:
        if key not in data:
            errors.append(f"Missing required manifest field: {key}")
    if errors:
        return errors

    mod_id = data.get("id")
    if not isinstance(mod_id, str) or not _ID_RE.match(mod_id):
        errors.append("Manifest 'id' must match '^palim-[a-z0-9-]+$'.")

    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        errors.append("Manifest 'name' must be a non-empty string.")

    engine = data.get("engine")
    if not isinstance(engine, str) or not _ENGINE_RE.match(engine):
        errors.append("Manifest 'engine' must match '^[a-z0-9-]+$'.")

    ver_errors = False
    for ver_key in ("version", "minHubVersion"):
        val = data.get(ver_key)
        if not isinstance(val, str) or not _SEMVER_RE.match(val):
            errors.append(f"Manifest '{ver_key}' must be semver (e.g. 0.1.0).")
            ver_errors = True
    if not ver_errors:
        if parse_semver(str(data["minHubVersion"])) > parse_semver(HUB_VERSION):
            errors.append(
                f"Module requires Hub >= {data['minHubVersion']}, current Hub is {HUB_VERSION}."
            )

    c_ver = data.get("contractVersion")
    m_contract = _CONTRACT_RE.match(c_ver) if isinstance(c_ver, str) else None
    if not m_contract:
        errors.append("Manifest 'contractVersion' must match 'MAJOR.MINOR'.")
    elif int(m_contract.group(1)) != SUPPORTED_CONTRACT_MAJOR:
        errors.append(
            f"Unsupported module contractVersion {c_ver} (Hub supports {SUPPORTED_CONTRACT_MAJOR}.x)."
        )

    prefix = data.get("toolPrefix")
    if not isinstance(prefix, str) or not _PREFIX_RE.match(prefix):
        errors.append("Manifest 'toolPrefix' must end with '_' (e.g. 'unity_').")

    ep = data.get("entrypoint")
    if (
        not isinstance(ep, dict)
        or ep.get("runtime") not in ("python", "binary")
        or not isinstance(ep.get("script"), str)
        or not ep["script"].strip()
    ):
        errors.append("Manifest 'entrypoint' must define runtime ('python'|'binary') and non-empty script.")

    cmds = data.get("commands")
    if not isinstance(cmds, list) or not cmds or not all(isinstance(c, str) and c in VALID_COMMANDS for c in cmds):
        errors.append("Manifest 'commands' must be a non-empty list of valid contract commands.")

    devmcp = data.get("devmcp")
    if not isinstance(devmcp, dict):
        errors.append("Manifest 'devmcp' must be an object.")
    else:
        port = devmcp.get("defaultPort")
        if isinstance(port, bool) or not isinstance(port, int) or not (1024 <= port <= 65535):
            errors.append("Manifest 'devmcp.defaultPort' must be an integer in 1024..65535.")
        prange = devmcp.get("portRange")
        if (
            not isinstance(prange, list)
            or len(prange) != 2
            or any(isinstance(p, bool) or not isinstance(p, int) or not (1024 <= p <= 65535) for p in prange)
            or prange[0] > prange[1]
        ):
            errors.append("Manifest 'devmcp.portRange' must be a [min, max] integer pair in 1024..65535.")
        tools = devmcp.get("canonicalTools")
        tools_manifest = devmcp.get("toolsManifest")
        if (
            not isinstance(tools, list)
            or not tools
            or not all(isinstance(t, str) and t.strip() for t in tools)
            or not isinstance(tools_manifest, str)
            or not tools_manifest.strip()
        ):
            errors.append("Manifest 'devmcp' must specify non-empty canonicalTools and toolsManifest.")

    runtimes = data.get("supportedRuntimes")
    if not isinstance(runtimes, list) or not runtimes or not all(isinstance(r, str) and r.strip() for r in runtimes):
        errors.append("Manifest 'supportedRuntimes' must be a non-empty string list.")

    upd = data.get("update")
    if upd is not None:
        if not isinstance(upd, dict):
            errors.append("Manifest 'update' must be an object.")
        else:
            if upd.get("provider") != "github":
                errors.append("Manifest 'update.provider' must be 'github'.")
            repo = upd.get("repo")
            if not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
                errors.append("Manifest 'update.repo' must match 'owner/repo'.")
            prefix_upd = upd.get("assetPrefix")
            if prefix_upd is not None and (not isinstance(prefix_upd, str) or not prefix_upd.strip()):
                errors.append("Manifest 'update.assetPrefix' must be a non-empty string when provided.")

    return errors


def load_module_manifest(manifest_path: Path) -> dict[str, Any]:
    """Loads and validates palim-module.json."""
    resolved = manifest_path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"Манифест модуля не найден: {resolved}")
    data = json.loads(resolved.read_text(encoding="utf-8-sig"))
    errors = validate_module_manifest(data)
    if errors:
        raise ValueError("Некорректный манифест модуля: " + "; ".join(errors))
    return data


class ModuleCliClient:
    """Subprocess CLI+JSON adapter for Palimpsest -> Palim Module calls."""

    def __init__(self, module_root: Path, *, python_exe: str | None = None, timeout_sec: float = 180.0) -> None:
        self.module_root = module_root.expanduser().resolve()
        self.manifest = load_module_manifest(self.module_root / MANIFEST_FILENAME)
        embedded_py = self.module_root / "python" / ("python.exe" if os.name == "nt" else "python3")
        if python_exe:
            self.python_exe = python_exe
        elif embedded_py.is_file():
            self.python_exe = str(embedded_py)
        else:
            self.python_exe = sys.executable
        self.timeout_sec = timeout_sec

    @property
    def module_id(self) -> str:
        return str(self.manifest["id"])

    def has_command(self, command: str) -> bool:
        return command in (self.manifest.get("commands") or ())

    def _base_command(self) -> list[str]:
        ep = self.manifest["entrypoint"]
        script_path = (self.module_root / str(ep["script"])).resolve()
        if not script_path.is_relative_to(self.module_root) or not script_path.is_file():
            raise FileNotFoundError(f"Точка входа модуля не найдена: {script_path}")
        if ep["runtime"] == "python":
            return [self.python_exe, str(script_path)]
        return [str(script_path)]

    def run_json(
        self,
        command: str,
        args: list[str] | None = None,
        *,
        allow_exit_codes: tuple[int, ...] = (0,),
    ) -> dict[str, Any]:
        """Executes `<entrypoint> <command> [args...] --json` and validates JSON envelope."""
        if not self.has_command(command):
            raise ValueError(f"Команда '{command}' не объявлена в манифесте модуля {self.module_id}.")

        cmd = [*self._base_command(), command, *(args or ()), "--json"]
        env = dict(os.environ)
        env["PALIM_ROOT"] = str(self.module_root)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{self.module_root}{os.pathsep}{existing_pp}" if existing_pp else str(self.module_root)

        proc = subprocess.run(
            cmd,
            cwd=str(self.module_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=self.timeout_sec,
            check=False,
        )

        raw_out = proc.stdout.strip()
        if not raw_out:
            err_detail = proc.stderr.strip() or f"exit code {proc.returncode}"
            raise ModuleContractError(
                f"Модуль {self.module_id} ({command}) не вернул JSON-ответ ({err_detail})."
            )
        try:
            payload = json.loads(raw_out)
        except json.JSONDecodeError as exc:
            raise ModuleContractError(
                f"Модуль {self.module_id} ({command}) вернул некорректный JSON: {raw_out[:200]}"
            ) from exc

        if not isinstance(payload, dict):
            raise ModuleContractError(f"Модуль {self.module_id} ({command}) вернул не-словарь JSON.")
        if not isinstance(payload.get("ok"), bool):
            raise ModuleContractError(f"Модуль {self.module_id} ({command}) вернул JSON без булева поля 'ok'.")

        if proc.returncode not in allow_exit_codes or payload.get("ok") is False:
            err_msg = str(payload.get("error") or proc.stderr.strip() or f"exit code {proc.returncode}")
            err_code = str(payload.get("code") or "MODULE_ERROR")
            raise ModuleContractError(err_msg, code=err_code, payload=payload)

        return payload

    def version(self) -> dict[str, Any]:
        return self.run_json("version")

    def detect(self, game_dir: Path) -> dict[str, Any]:
        return self.run_json("detect", ["--game-dir", str(game_dir)])

    def doctor(self, *, game_dir: Path | None = None, workspace_dir: Path | None = None) -> dict[str, Any]:
        args: list[str] = []
        if workspace_dir is not None:
            args.extend(["--workspace", str(workspace_dir)])
        if game_dir is not None:
            args.extend(["--game-dir", str(game_dir)])
        return self.run_json("doctor", args, allow_exit_codes=(0, 1, 2))
