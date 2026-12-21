---
name: verify
description: Project-local verification driver for blender-mcp (headless hammer suite and real GUI Blender Computer-Use verification via Visual-Anchor Dual-Oracle assertions).
---

# Verify blender-mcp

This project has two verification surfaces:

1. Headless Rust + Blender Python hammer suite (`scripts/run_hammer_suite.py`) for protocol, schema, fuzz, differential, fault-injection, state-machine, media, soak, and mutation verification.
2. Real GUI Blender 5.2 addon verification (`scripts/gui_computer_use_driver.py`) for `View3D > Sidebar > MCP Bridge` using Orca Computer Use, dual-orientation WinRT OCR, and dual-oracle assertions.

## Doctor

Check all local prerequisites before running live GUI verification:

```powershell
python scripts/gui_computer_use_driver.py --doctor
```

Run built-in positive and negative controls offline (no foreground window takeover):

```powershell
python scripts/gui_computer_use_driver.py --self-test
```

## Launch & Drive

### Headless Full Verification

```powershell
python scripts/run_hammer_suite.py --jobs 4
python scripts/verify_gui_addon.py --headless-smoke
```

### Live GUI Computer-Use Verification

On Windows, Blender renders via OpenGL/Vulkan and exposes no UI Automation controls for viewport panels or preferences checkboxes, and `orca computer capabilities` reports `supports.input.background: false`.

Before running `--execute-gui`, stop and ask the user for explicit permission to pass `--restore-window` (brief foreground focus and real pointer/keyboard takeover on an isolated Blender window). Only after the user agrees, run:

```powershell
python scripts/gui_computer_use_driver.py --execute-gui --allow-foreground --out-dir "$env:TEMP\blender-mcp-gui-cu-run"
```

## Methodology: Visual-Anchor Dual-Oracle State Machine

- **Hermetic Fixture:** Spawns GUI Blender with isolated `APPDATA`, `BLENDER_USER_CONFIG`, `BLENDER_USER_SCRIPTS`, ephemeral `BLENDER_PORT`, and `BLENDER_MCP_INSTANCE_FILE`. Never mutates the user's real `%APPDATA%` Blender profile.
- **Dual-Orientation OCR Locator:** Runs 2x-upscaled Windows WinRT OCR (`Windows.Media.Ocr`) horizontally (0 deg) for menus, buttons, and status text, and rotated 270 deg CCW (inverted back to window pixels) for Blender's vertical sidebar tabs (`MCP Bridge`). Word-span matching isolates `"MCP Bridge"` from adjacent vertical tabs like `"Animation"`.
- **Dual Oracles:** Every transition asserts both Visual Oracle (OCR status, 10-char masked token, anti-64-char token leak check, ROI pixel MAE redraw check) and Protocol Oracle (`instance.json`, `blender-mcp.exe` JSON-RPC `status`/`scene_read`, TCP connect check).
- **In-Window Preferences Navigation:** Because Windows `orca computer list-windows` only reports the app's main window, Step 1 switches the main window's 3D Viewport area to `Preferences` via the Editor Type menu, enables `Rust Blender CRUD MCP Bridge` using closed-loop protocol verification, and switches the area back to `3D Viewport`.

## Evidence

Every `--execute-gui` run writes into `--out-dir`:

- `gui_cu_report.json` and `gui_cu_report.md`: per-step pass/fail results and details.
- `s0_*.png` .. `s8_*.png`: raw window captures for each step.
- `*_debug.png` and `*_annotated.png`: OCR bounding boxes, highlighted targets, and red click crosshairs.
- `blender_phase1.log` and `blender_phase2.log`: isolated GUI Blender stdout/stderr logs.

Visually inspect the key screenshots (`s2_running`, `s3_stopped`, `s4_restarted`, `s5_after_new_scene`, `s6_after_open_file`, `s7_after_shutdown_no_mouse`, `s8_restart`) before reporting success.

## Cleanup

The driver tracks only its own spawned `proc.pid` and terminates it in `finally`, leaving user Blender windows untouched and preserving `--out-dir` evidence.

## Gotchas

- Never pass `--restore-window` or `--allow-foreground` without explicit user agreement first.
- Never run live GUI Blender simultaneously with parallel `run_hammer_suite.py` workers if testing timing-sensitive redraws.
- Always convert OCR pixels using `action_x = px / screenshot.scale`, `action_y = py / screenshot.scale`.
- After `open_file` (which passes `load_ui=False`), Blender can still reset the active sidebar tab category on reload; the driver checks the panel and re-selects the vertical `MCP Bridge` tab via rotated OCR if needed before asserting panel state.
- See feature checklists under `features/README.md`.
