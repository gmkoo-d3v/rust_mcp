# Feature: GUI Blender 5.2 Addon (`View3D > Sidebar > MCP Bridge`)

## Journey Steps and Dual-Oracle Assertions

1. **Preferences Enablement (`step1_enable_addon_via_preferences_ui`)**
   - Action: Dismiss first-run Quick Setup / splash, switch 3D Viewport area to `Preferences`, open `Add-ons`, filter `Rust Blender`, click enable checkbox, switch back to `3D Viewport`.
   - Oracle: `instance.json` created on isolated port, `userpref.blend` written in isolated `BLENDER_USER_CONFIG`.
2. **Sidebar Open & Running State (`step2_sidebar_tab_and_running_dual_oracle`)**
   - Action: Open Sidebar (`N` if closed), click vertical `MCP Bridge` tab located via 270 deg CCW OCR.
   - Visual Oracle: `Status: Running (127.0.0.1:<port>)`, `Token: <10chars>...`, `Stop MCP Bridge` visible; no >= 16-char substring of the 64-char token visible.
   - Protocol Oracle: `blender-mcp.exe` `blender_session status` returns `mode="gui"` with matching port; `scene_read` succeeds.
3. **Stop Button Click (`step3_click_stop_button_dual_oracle`)**
   - Action: Real pointer click on `Stop MCP Bridge`.
   - Visual Oracle: `Status: Stopped` and `Start MCP Bridge` visible; non-zero pixel MAE vs Step 2.
   - Protocol Oracle: TCP port refused.
4. **Start Button Click (`step4_click_start_button_dual_oracle`)**
   - Action: Real pointer click on `Start MCP Bridge`.
   - Visual Oracle: `Status: Running (127.0.0.1:<port>)`, new 10-char masked token, `Stop MCP Bridge`, no full-token leak.
   - Protocol Oracle: `blender_session status` (`mode="gui"`) and `scene_read` succeed.
5. **`scene_manage new_scene` Survival (`step5_new_scene_survival_dual_oracle`)**
   - Action: MCP `object_create` (`CuGuiProbeCube`) -> `save_file` -> `scene_manage new_scene`.
   - Visual Oracle: Panel remains `Status: Running` with `Stop MCP Bridge` (proves `read_homefile` kept addon & timer alive).
   - Protocol Oracle: `scene_read` succeeds and `CuGuiProbeCube` is absent.
6. **`open_file` + Real Tab Re-Selection (`step6_open_file_and_tab_reselect_dual_oracle`)**
   - Action: MCP `open_file` on saved `.blend`; if UI switched active tab, click vertical `MCP Bridge` tab via Computer Use.
   - Visual Oracle: Panel shows `Status: Running` + masked token + `Stop MCP Bridge`.
   - Protocol Oracle: `scene_read` confirms `CuGuiProbeCube` restored.
7. **MCP `shutdown` Immediate Redraw (`step7_mcp_shutdown_immediate_redraw_no_mouse`)**
   - Action: MCP `blender_session shutdown`, wait briefly with zero mouse movement, capture via read-only `get-app-state`.
   - Visual Oracle: Panel redrew immediately to `Status: Stopped` + `Start MCP Bridge` with non-zero pixel MAE.
   - Protocol Oracle: TCP port refused.
8. **Vanilla Restart Persistence (`step8_restart_persistence_dual_oracle`)**
   - Action: Close Phase 1 Blender, launch fresh Phase 2 GUI Blender on same isolated config with no `--python` script, dismiss splash, open Sidebar, click `MCP Bridge`.
   - Visual Oracle: `Status: Running (127.0.0.1:<port>)` + masked token + `Stop MCP Bridge`.
   - Protocol Oracle: `userpref.blend` present, `blender_session status` (`mode="gui"`) and `scene_read` succeed, zero orphan processes on exit.
