# Palimpsest (`hub/`)

Core orchestration package for the Palimpsest desktop shell.

## Components

- `fs_utils.py`: Stdlib directory removal (`rmtree_safe`), safe ZIP extraction, SHA-256 hashing, ASCII slugify, semver parsing, and TCP port allocation.
- `module_client.py`: Manifest validator (`palim-module.json`) and subprocess `--json` CLI client (`ModuleCliClient`).
- `module_manager.py`: Registry of installed modules (`%LOCALAPPDATA%/Palimpsest/modules/`), GitHub Releases catalog/bootstrap install & SHA-256-verified updates, compatibility checks (`check_compatibility`), preferred AI provider persistence, Zone 2 draft sync, and `dev-override` overrides (`hub.json` / `PALIM_MODULE_DIR`).
- `mcp_bridge.py`: Engine-agnostic `stdio` <-> TCP JSON-RPC 2.0 MCP bridge (`palimpsest.py mcp`) with `authToken` injection and dynamic `toolsManifest` fallback.
- `steam_scan.py`: Engine-agnostic Steam VDF/manifest scanner with `detectSignatures` pre-filtering and `detect --json` routing.
- `drafts.py`: Draft lifecycle (`%LOCALAPPDATA%/Palimpsest/drafts/`) via `ModuleCliClient`.
- `providers.py`: Subscription AI CLI/IDE provider adapters (`agy`, `claude`, `codex`, `cursor`, `vscode`, `copilot`) with `PALIM_BRIEF.md` and MCP snippet generation.
- `launcher.py`: WebView2 desktop launcher with authenticated localhost HTTP bridge fallback.
- `ui/`: `PalimUiApi` service layer and frontend HTML/CSS/JS assets.
