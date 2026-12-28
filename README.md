# BSM Marketplace

Official plugin and theme catalog for [Bedrock Server Manager](https://github.com/DMedina559/bedrock-server-manager).

## Adding This Catalog to BSM

In Bedrock Server Manager, open **Global → BSM Marketplace → Manage Sources → Add Source** and choose one of the following:

- **GitHub Repository (Recommended)**
  - **Source Type**: `GitHub Repository`
  - **Mode**: `catalog`
  - **Location**: `DMedina559/bsm-market`
  - **Ref**: *(leave blank to prefer releases, or pin to `main`)*
  - **Token**: *(optional; only needed for private forks or higher GitHub API rate limits)*
- **HTTPS Catalog**
  - **Source Type**: `HTTP/HTTPS Catalog`
  - **Mode**: `catalog`
  - **Location**: `https://raw.githubusercontent.com/DMedina559/bsm-market/main/catalog.json`
- **Local Directory (Development)**
  - **Source Type**: `Local Directory`
  - **Mode**: `catalog`
  - **Location**: Path to your local clone of this repository

### Required Permissions

- **Browse sources & catalog**: `marketplace:read`
- **Add, edit, and sync sources**: `marketplace:manage`
- **Delete sources**: `marketplace:delete`
- **Install or upgrade plugins**: `plugins:manage`
- **Install or upgrade themes**: `themes:manage`

## Available Plugins

| Plugin | Version | Type | Permissions | Description |
| --- | --- | --- | --- | --- |
| **API Docs Generator** (`api_docs_generator`) | `1.5.0` | `.py` | — | Automatically generates Markdown documentation for registered plugin APIs and application events. |
| **Config Editor** (`config_editor`) | `2.0.0` | `.py` | `path:servers`, `servers:read` | Edit server configuration options, variables, and secrets under `config/default`. |
| **Dynamic Page Test** (`dynamic_page_test`) | `3.0.0` | `.py` | — | Reference plugin exercising Native JSON UI Schema 2.0.0 components and actions. |
| **Friends List** (`friends_list`) | `2.0.0` | `.py` | — | Manage friends, send and respond to friend requests, block users, and share status notes through a Native JSON UI. |
| **Gamertag Lookup** (`gamertag_lookup`) | `0.3.0` | `.py` | `players:manage` | Look up Xbox gamertags and bulk import verified XUIDs. |
| **NetherNet Hibernation** (`nethernet_hibernation`) | `1.2.0` | `.py` | `diagnostics:read`, `properties:read`, `servers:lifecycle`, `servers:read` | Zero-player BDS hibernation with instant NetherNet discovery response and seamless on-demand wake on Minecraft join. |
| **Ping Example** (`ping_plugin`) | `2.2.0` | `.py` | — | Example plugin that publishes a typed ping event after server startup. |
| **Pong Example** (`pong_plugin`) | `2.2.0` | `.py` | — | Example plugin that logs ping events emitted by `ping_plugin`. |

### Gamertag Lookup Custom Provider Keys

Built-in provider tokens (`geysermc_token`, `playerdb_token`) are configured in **Administration → Credentials**. If you add an authenticated custom lookup provider in **Plugin Settings**, store its API key as a protected key file under your BSM config directory:

```text
<config_dir>/credentials/plugins/gamertag_lookup/providers/provider-<id>/host-<hostname>.key
```

The filename binds the secret to both the provider `id` and HTTPS `hostname` so changing either cannot forward the key to a different host.

## Available Themes

All 14 custom themes support both **Light** and **Dark** display modes and **Comfortable** / **Compact** densities:

| Theme | ID | Notes |
| --- | --- | --- |
| **Amethyst** | `amethyst` | Purple amethyst palette |
| **Ancient City** | `ancient_city` | Deep sculk teal palette |
| **Animated Pride** | `pride` | Rainbow accent (respects reduced motion) |
| **Cherry Grove** | `cherry_grove` | Soft pink blossom palette |
| **Copper Workshop** | `copper_workshop` | Oxidized teal & copper accents |
| **Deepslate** | `deepslate` | Cool slate & cyan palette |
| **Desert Temple** | `desert_temple` | Warm sandstone palette |
| **Nether** | `nether` | Crimson & ember palette |
| **Ocean Monument** | `ocean_monument` | Prismarine & sea-lantern palette |
| **Overworld Classic** | `overworld_classic` | Classic emerald & grass palette |
| **Redstone** | `redstone` | Charcoal & redstone crimson palette |
| **Retro Linux Console** | `retro_linux_console` | Green CRT dark mode / paper terminal light mode |
| **Snowy Taiga** | `snowy_taiga` | Frosty evergreen palette |
| **The End** | `the_end` | Obsidian & end-purple palette |

## Repository Structure

```text
bsm-market/
├── catalog.json                # Generated marketplace index (metadata, SHA-256 hashes, theme palettes)
├── plugins/                    # Standalone .py plugins and package plugin directories
├── themes/                     # Custom BSM CSS themes
├── scripts/sync_catalog.py     # Regenerates catalog.json from plugins/ and themes/
└── .github/workflows/
    └── sync-catalog.yml        # Automated catalog sync workflow
```

## Contributing

1. Add a standalone `.py` plugin or package directory under `plugins/`, or a `.css` theme under `themes/`.
   Themes exported from BSM Theme Studio include a header comment automatically parsed by `sync_catalog.py`:
   ```css
   /*
    * Theme: My Theme
    * Description: Short summary of the theme
    * Author: your-handle
    * Version: 1.0.0
    */
   ```
2. Regenerate `catalog.json` (computes SHA-256 digests, extracts plugin AST metadata, and parses theme metadata & `preview_colors`):
   ```bash
   python3 scripts/sync_catalog.py
   ```
3. Commit your plugin/theme alongside the updated `catalog.json` and open a pull request.

## License

This repository is licensed under the [MIT License](LICENSE).
