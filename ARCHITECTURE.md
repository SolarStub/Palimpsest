# Palimpsest Architecture

`Palimpsest` (`palimpsest`) is the engine-agnostic desktop orchestrator, game library scanner, draft manager, AI provider launcher, and module manager for `Palim` engine modules (starting with `Palim: Unity` / `palim-unity`).

## 1. Module Map

```text
palimpsest/
├── ARCHITECTURE.md            # Structural map and Palimpsest <-> Module boundary
├── README.md                  # Overview and quick start
├── start.cmd                  # Windows launcher (pythonw / python)
├── palimpsest.py              # CLI entrypoint launching the desktop UI
├── hub/
│   ├── README.md              # Internal orchestration package documentation
│   ├── fs_utils.py            # Stdlib filesystem, slug, port, and semver helpers
│   ├── module_client.py       # palim-module.json validator and CLI+JSON subprocess client
│   ├── module_manager.py      # Installed module registry (%LOCALAPPDATA%/Palimpsest/modules/), catalog/release installs, compatibility, dev-override
│   ├── mcp_bridge.py          # Engine-agnostic stdio <-> TCP MCP bridge with authToken & manifest tools fallback
│   ├── steam_scan.py          # Engine-agnostic Steam VDF scanner + detectSignatures routing
│   ├── drafts.py              # Draft lifecycle (%LOCALAPPDATA%/Palimpsest/drafts/) via ModuleCliClient
│   ├── providers.py           # Subscription AI provider adapters (CLI & IDE) + PALIM_BRIEF.md
│   ├── launcher.py            # WebView2 desktop shell + authenticated localhost HTTP fallback
│   └── ui/
│       ├── api.py             # PalimUiApi backend exposed to WebView2 / HTTP bridge
│       └── assets/            # Frontend (index.html, styles.css, app.js)
└── tests/                     # Unit and contract integration tests (unittest)
```

## 2. Dependency Boundary

`Palimpsest` -> (subprocess CLI + `--json` via `palim-module.json`) -> `Palim Module` (`palim-unity`, etc.)

1. `Palimpsest` reads `palim-module.json` (`contractVersion: "1.0"`, `minHubVersion <= HUB_VERSION`).
2. `Palimpsest` discovers games via Steam VDF / extra directories and routes detection through active modules (`detect --game-dir <dir> --json`).
3. Module resolution priority: `PALIM_MODULE_DIR` env var -> `hub.json` `dev_overrides` -> installed `%LOCALAPPDATA%/Palimpsest/modules/<id>/` -> sibling dev auto-discovery (`../palim-*` containing `palim-module.json`).
