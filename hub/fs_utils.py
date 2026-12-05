#!/usr/bin/env python3
"""Stdlib filesystem, naming, semver, and port helpers for Palimpsest."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import socket
import stat
import zipfile
from pathlib import Path
from typing import Iterable


def default_hub_data_root() -> Path:
    """Returns %LOCALAPPDATA%/Palimpsest on Windows or ~/.local/share/palimpsest elsewhere."""
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local_app).expanduser().resolve() if local_app else (Path.home() / "AppData" / "Local")
        return base / "Palimpsest"
    return Path.home() / ".local" / "share" / "palimpsest"


def _handle_remove_readonly(func, path: str, _exc_info) -> None:  # noqa: ANN001
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def rmtree_safe(target: Path) -> None:
    """Recursively deletes a directory, clearing read-only attributes on Windows."""
    resolved = target.expanduser().resolve()
    if not resolved.exists():
        return
    if sys_on_error := ({"onexc": _handle_remove_readonly} if hasattr(shutil, "rmtree") else {}):
        try:
            shutil.rmtree(resolved, **sys_on_error)
        except TypeError:
            shutil.rmtree(resolved, onerror=_handle_remove_readonly)  # type: ignore[call-arg]


def slugify_name(raw_name: str, fallback: str = "ModProject") -> str:
    """Converts an arbitrary title into a filesystem- and identifier-safe ASCII token."""
    cleaned = "".join(ch for ch in raw_name.strip() if ch.isalnum() or ch == "_")
    if not cleaned or cleaned[0].isdigit():
        return fallback
    return cleaned


def parse_semver(raw: str) -> tuple[int, int, int]:
    """Parses MAJOR.MINOR.PATCH (stripping optional pre-release suffix) into an int tuple."""
    core = raw.strip().split("-", 1)[0]
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", core)
    if not m:
        raise ValueError(f"Invalid semver string: {raw!r}")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    """Returns True if TCP port on loopback is currently bindable."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def allocate_port(
    start_port: int = 27015,
    *,
    min_port: int = 27015,
    max_port: int = 27099,
    used_ports: Iterable[int] = (),
) -> int:
    """Allocates the first unused and bindable port within [min_port, max_port]."""
    used = {int(p) for p in used_ports}
    lo = max(1024, int(min_port))
    hi = min(65535, int(max_port))
    first = max(lo, int(start_port))
    for candidate in range(first, hi + 1):
        if candidate not in used and is_port_free(candidate):
            return candidate
    for candidate in range(lo, first):
        if candidate not in used and is_port_free(candidate):
            return candidate
    raise RuntimeError(f"Нет свободных TCP-портов в диапазоне {lo}..{hi}.")


def compute_sha256(file_path: Path) -> str:
    """Computes lowercase hex SHA-256 digest of a file."""
    hasher = hashlib.sha256()
    with file_path.open("rb") as fh:
        while chunk := fh.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def safe_extract_zip(zip_path: Path, dest_dir: Path, *, label: str = "архиве") -> int:
    """Safely extracts a ZIP archive into dest_dir, blocking ZipSlip path traversal."""
    resolved_dest = dest_dir.expanduser().resolve()
    resolved_dest.mkdir(parents=True, exist_ok=True)
    extracted = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            rel_name = member.filename.replace("\\", "/")
            if not rel_name or rel_name.startswith("/") or (len(rel_name) >= 2 and rel_name[1] == ":"):
                raise ValueError(f"Недопустимый абсолютный путь в {label}: '{member.filename}'")
            target = (resolved_dest / rel_name).resolve()
            if target != resolved_dest and not target.is_relative_to(resolved_dest):
                raise ValueError(f"Обнаружен выход за пределы каталога (ZipSlip) в {label}: '{member.filename}'")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src_fh, target.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh)
            extracted += 1
    return extracted
