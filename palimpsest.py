#!/usr/bin/env python3
"""Root CLI entrypoint for Palimpsest."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from hub.launcher import main  # noqa: E402

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "mcp":
        from hub.mcp_bridge import main as mcp_main

        mcp_main(sys.argv[2:])
    else:
        main()
