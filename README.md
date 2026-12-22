# blender-mcp

`blender-mcp` is a local Model Context Protocol (MCP) server for Blender 5.2 LTS on Windows, macOS, and Linux. It pairs a Rust stdio JSON-RPC 2.0 server (`blender-mcp.exe` on Windows, `blender-mcp` on macOS and Linux) with a Blender Python bridge (`python/blender_mcp_bridge.py` and `python/bridge/`).

The Rust server validates every tool call, enforces filesystem boundaries, manages Blender process lifecycles, and handles PNG stitching and OpenPose rasterization. The Python bridge runs inside Blender's main thread over a loopback TCP socket and exposes a GUI sidebar panel at **View3D > Sidebar > MCP Bridge**.

## Requirements

- Windows x64 (GNU or MSVC toolchain), macOS (Apple Silicon or Intel), or Linux (x64 or arm64)
- Rust stable toolchain for the host target. Cargo uses the host target automatically.
- Blender 5.2 LTS:
  - Windows default: `C:\Program Files\Blender Foundation\Blender 5.2\blender.exe`
  - macOS default: `/Applications/Blender.app/Contents/MacOS/Blender`
  - Linux default: `blender` on `PATH`, then `/usr/bin/blender`, `/usr/local/bin/blender`, `/snap/bin/blender`
- Python 3.10 or newer for test and verification scripts
- FFmpeg (optional; required only when `vse_edit` encodes MP4 output)

## Quick start

1. Build the release binary from the repository root:

	```sh
	cargo build --release
	```

	Cargo writes `target\release\blender-mcp.exe` on Windows and `target/release/blender-mcp` on macOS and Linux.

2. Register the server in your MCP client configuration (use your own paths for `command`, `BLENDER_BRIDGE_SCRIPT`, and `BLENDER_MCP_ROOTS`):

	```json
	{
		"mcpServers": {
			"blender-mcp": {
				"command": "/path/to/blender-mcp/target/release/blender-mcp",
				"env": {
					"BLENDER_EXECUTABLE": "/path/to/Blender",
					"BLENDER_BRIDGE_SCRIPT": "/path/to/blender-mcp/python/blender_mcp_bridge.py",
					"BLENDER_AUTO_LAUNCH": "headless",
					"BLENDER_MCP_ROOTS": "/path/to/your/workspace",
					"BLENDER_ALLOW_EXEC_BPY": "false"
				}
			}
		}
	}
	```

	On Windows, use `C:/path/to/blender-mcp/target/release/blender-mcp.exe` for `command` and set `BLENDER_EXECUTABLE` only when Blender is outside the default path.

3. Install the optional GUI Blender addon:

	```sh
	python scripts/verify_gui_addon.py --install
	```

	The default addon target is platform specific:

	- Windows: `%APPDATA%\Blender Foundation\Blender\5.2\scripts\addons\blender_mcp_bridge\__init__.py`
	- macOS: `~/Library/Application Support/Blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py`
	- Linux: `${XDG_CONFIG_HOME:-~/.config}/blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py`

	If `BLENDER_USER_SCRIPTS` is set, the target is `<BLENDER_USER_SCRIPTS>/addons/blender_mcp_bridge/__init__.py`. You can also install the addon through MCP by calling `blender_session` with `{"action": "install_addon"}`. In Blender, open **Edit > Preferences > Add-ons**, enable **Rust Blender CRUD MCP Bridge**, and press `N` in the 3D Viewport to open the **MCP Bridge** sidebar tab.

## Configuration

The server reads all settings from environment variables.

| Variable | Default | Description |
| --- | --- | --- |
| `BLENDER_EXECUTABLE` | Platform default listed under Requirements | Path to the Blender executable. |
| `BLENDER_LAUNCHER` | unset | Optional wrapper executable used when launching GUI Blender. |
| `BLENDER_HOST` | `127.0.0.1` | Loopback address for the bridge TCP listener. |
| `BLENDER_PORT` | `19876` | TCP port for the bridge listener (`0` selects an ephemeral port). |
| `BLENDER_BRIDGE_SCRIPT` | `<repo>/python/blender_mcp_bridge.py` | Entry script passed to Blender on launch. |
| `BLENDER_AUTO_LAUNCH` | `headless` | Launch mode when no running bridge exists (`headless`, `gui`, or `none`). |
| `BLENDER_FACTORY_STARTUP` | `false` | Passes `--factory-startup` when launching Blender (`1`, `true`, or `yes`). |
| `BLENDER_MCP_TOKEN` | unset | Optional static shared token. When unset, the bridge generates a 256-bit random token and writes it to `instance.json`. |
| `BLENDER_MCP_INSTANCE_FILE` | Platform cache path listed below | Atomic session metadata file (`port`, `token`, `pid`, `started`). |
| `BLENDER_MCP_ROOTS` | `<cwd>` and `<temp>/blender_mcp_renders` | Allowed directories for all file reads and writes. |
| `BLENDER_MCP_VAAPI_DEVICE` | first `/dev/dri/renderD*` (else `/dev/dri/renderD128`) | VAAPI render node override for `h264_vaapi` encodes. |
| `BLENDER_ALLOW_EXEC_BPY` | `true` | Set to `false`, `0`, or `no` to disable the `execute_bpy` tool. |
| `BLENDER_STARTUP_TIMEOUT_MS` | `45000` | Startup wait timeout in milliseconds, clamped to `5000..=300000`. |

Default `BLENDER_MCP_INSTANCE_FILE` paths:

- Windows: `%LOCALAPPDATA%\rust-blender-mcp\instance.json`
- macOS: `~/Library/Caches/rust-blender-mcp/instance.json`
- Linux: `$XDG_STATE_HOME/rust-blender-mcp/instance.json`, then `~/.local/state/rust-blender-mcp/instance.json`, then `$XDG_RUNTIME_DIR/rust-blender-mcp/instance.json`, then `<temp>/rust-blender-mcp/instance.json`

`BLENDER_MCP_ROOTS` uses `;` as the delimiter on Windows and `:` on macOS and Linux. On POSIX systems a `;` inside a root path is preserved as part of that path, never treated as a delimiter. Rust and Python use the same rules.

## MCP tools

The server publishes 15 flat-schema tools. Unknown parameters and invalid types are rejected in Rust before reaching Blender.

| Tool | Purpose |
| --- | --- |
| `blender_session` | Check `status`, `connect`, `launch_gui`, `launch_headless`, `install_addon`, or `shutdown` the bridge. |
| `scene_read` | Inspect active scene metadata, render engine, world, collections, objects, materials, and cuts. |
| `scene_manage` | Run `new_scene`, `open_file`, `save_file`, `update_settings`, `import_asset`, `export_asset`, `list_blend_contents`, `append_blend`, `link_blend`, `save_asset_blend`, and `purge_orphans`. |
| `object_create` | Create `MESH` primitives, `LIGHT`, `CAMERA`, `EMPTY`, or `ARMATURE` objects with optional `snap_to` and `look_at`. |
| `object_read` | List objects or inspect transforms, evaluated world bounds, modifiers, materials, and hierarchy. |
| `object_update` | Update transforms, `look_at`, `snap_to`, `COPY` or `LINKED` duplicates, `placements`, `replace_with_collection`, `parent_bone`, `auto_key`, and `apply_transform`. |
| `object_delete` | Delete objects by name with optional child-hierarchy and orphan cleanup. |
| `collection_crud` | Create, read, update, reparent, hide, or delete scene collections while preserving unshared objects when `delete_objects` is `false`. |
| `material_crud` | Create, read, update, delete, or assign PBR materials and textures with physical scalar bounds and UV fallback. |
| `modifier_crud` | Create, read, update, apply, or delete object modifiers with multi-user mesh isolation. |
| `armature_pose` | Create humanoid rigs, read skeletons, apply presets and poses, keyframe poses, aim bones, bake or keep IK, mirror poses, equip outfits, and project 2D OpenPose joints. |
| `camera_timeline` | Aim cameras, frame perspective or orthographic shots, manage background overlays, animate camera motions, manage cuts, and edit object, camera, light, modifier, and material keyframes. |
| `render_capture` | Render single frames, `quad_view` grids, stamped `storyboard` sheets, `mock_video` MP4s, multi-pass `sequence` jobs (`beauty`, 16-bit `depth`, `lineart`, `normal`, `clay`, `silhouette_mask`, `openpose`), and `shot_manifest.json`. |
| `vse_edit` | Edit a dedicated Blender Video Sequencer scene (`setup`, `timeline`, `add_media`, `trim`, `arrange`, `subtitle`, `audio`, `transition`, `color`, `render`, `save`) with atomic rollback and platform H.264 encoding. |
| `execute_bpy` | Run guarded main-thread Python inside Blender with timeout and JSON output (disabled when `BLENDER_ALLOW_EXEC_BPY=false`). |

## Cross-platform behavior

- **Boundary layer.** `src/platform.rs` and `python/bridge/platform_compat.py` hold every host policy for executable lookup, instance paths, addon targets, root delimiters, Blender config directory blocking, system font directories, Cycles GPU backends, VSE fonts, and VSE encoder order.
- **Cycles GPU.** macOS probes `METAL`. Windows and Linux probe `OPTIX`, `CUDA`, `HIP`, and `ONEAPI` in that order. When no backend exposes a GPU device, Cycles uses CPU and reports a warning.
- **VSE encoders.** The default `encoder` is `auto`. It runs a 1-frame preflight encode for each candidate in platform order:
	- macOS: `h264_videotoolbox`, `libx264`
	- Windows: `h264_nvenc`, `h264_amf`, `h264_qsv`, `libx264`
	- Linux: `h264_nvenc`, `h264_vaapi`, `h264_qsv`, `libx264`

	Explicit values are `h264_nvenc`, `h264_videotoolbox`, `h264_vaapi`, `h264_amf`, `h264_qsv`, and `libx264`. An explicit encoder never falls back to another encoder. It returns `UNSUPPORTED` when unavailable or when preflight fails. The render result reports `encoder` and `hardware_accelerated`.
- **VSE fonts.** Font tokens are `default`, `sans`, `serif`, `mono`, `noto`, `apple_gothic`, `malgun`, `malgunbd`, `gulim`, `batang`, and `dotum`. On Windows, `default` and `malgun` resolve to `C:\Windows\Fonts\malgun.ttf` first. On macOS, `default` probes `AppleSDGothicNeo.ttc`, `AppleGothic.ttf`, `Helvetica.ttc`, and `SFNS.ttf`. On Linux, `default` probes Noto CJK, Nanum, DejaVu, and Liberation files under `/usr/share/fonts` and `/usr/local/share/fonts`, then `fc-match`. When no system font exists for `default` or an omitted font, subtitles use Blender's built-in font.

## Security and safety boundaries

- **Loopback transport and token auth.** The bridge binds to `127.0.0.1` and verifies a 256-bit token with constant-time comparison (`hmac.compare_digest`). The GUI sidebar displays only the first 10 characters followed by `...`.
- **Filesystem sandbox.** Both Rust (`src/config.rs`, `src/platform.rs`) and Python (`python/bridge/security.py`, `python/bridge/platform_compat.py`) restrict file access to `BLENDER_MCP_ROOTS` roots. They reject `..` traversal, trailing dot or space smuggling, dangling symlinks and Windows reparse points, alternate data streams, Windows reserved DOS device names, Python script extensions (`.py`, `.pyc`, `.pyo`, `.pyw`, `.pth`), and Blender `startup`, `addons`, and `config` paths. Blender config blocking covers `Blender Foundation` paths, macOS `Application Support/Blender` paths, Linux `.config/blender` paths, and `blender/<major>.<minor>/config` paths. Windows compares root prefixes case-insensitively after trimming trailing dots and spaces; macOS and Linux compare root prefixes case-sensitively without trimming. Extension, restricted directory, and protected filename checks stay case-insensitive on all platforms.
- **Safe defaults.** `scene_manage` `open_file` defaults to `use_scripts=false`. `scene_manage` `new_scene` uses `read_homefile(..., load_ui=False, use_factory_startup=True)` so GUI addons remain loaded. Raster outputs enforce `.png` extensions and a `16,777,216` pixel cap (`4096x4096`).
- **Cancellation and desync isolation.** `src/dispatch.rs` binds `notifications/cancelled` strictly to the owning in-flight request, and `src/bridge.rs` latches `BUSY_DESYNC` on synchronous timeouts while keeping probe commands (`status`, `job_status`, `job_cancel`, `job_force_release`, `shutdown`) reachable.

## Architecture and repository layout

- `src/`: Rust stdio MCP server (`main.rs`, `mcp.rs`, `schemas.rs`, `dispatch.rs`, `bridge.rs`, `session.rs`, `config.rs`, `platform.rs`, `postprocess.rs`, `png_ops.rs`).
- `python/`: Blender addon entry (`blender_mcp_bridge.py`) and bridge modules (`python/bridge/`), including `platform_compat.py`.
- `tests/`: Rust integration, negative schema fuzz, fault-injection, and formal verification suites.
- `python/tests/`: Headless Blender regression suites (run via `python/tests/run_all.py`).
- `scripts/`: Repo invariant linter, mutation test runner, hammer suite, and GUI addon verification drivers.
- `docs/`: Architecture and implicit contracts ([docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)) and GUI verification runbook ([docs/GUI_VERIFICATION_RUNBOOK.md](docs/GUI_VERIFICATION_RUNBOOK.md)).

## Verification and testing

Run these commands from the repository root after editing code:

```sh
# Rust lint gate
cargo clippy --all-targets -- -D warnings

# Rust unit, integration, fuzz, and formal verification suites
cargo test --lib
cargo test --test cancel_ownership_model --test formal_dispatch_transport_model --test formal_sandbox_and_png_bounds -- --nocapture
cargo test --test schema_negative_fuzz

# Repo architectural invariants and headless GUI addon smoke
python scripts/check_repo_invariants.py
python scripts/verify_gui_addon.py --headless-smoke

# All Blender Python regression suites in parallel
python python/tests/run_all.py --jobs 4

# Mutation testing suite (166 mutants)
python scripts/mutation_test.py

# Unified release gate
python scripts/run_hammer_suite.py --jobs 4
```

For manual and automated live GUI panel checks on Blender 5.2, follow [docs/GUI_VERIFICATION_RUNBOOK.md](docs/GUI_VERIFICATION_RUNBOOK.md).

## Known limits

- Live Blender runs are verified on Windows 11 with Blender 5.2 LTS. macOS and Linux policies are covered by host-independent unit tests and cross-compiled with `cargo check --all-targets --target x86_64-unknown-linux-gnu` and `--target aarch64-apple-darwin`.
- Automated live GUI clicking (`scripts/gui_computer_use_driver.py --execute-gui`) uses Windows WinRT OCR and Orca Computer Use with explicit foreground consent (`--allow-foreground`). It is Windows-only.
- `vse_edit` hardware encoding depends on the FFmpeg build and the platform driver. `auto` falls back to `libx264`. An explicit encoder does not fall back.

## Third-party notices

See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for Rust dependency licenses and external runtime tools.
