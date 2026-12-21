#!/usr/bin/env python3
"""Unit and negative-control tests for scripts/gui_computer_use_driver.py.

Runs cleanly inside Blender's bundled Python (stdlib-only) and standalone Python without
touching any live window or foreground focus.
"""
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
PYTHON_DIR = REPO_ROOT / "python"
for _p in (str(SCRIPTS_DIR), str(PYTHON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gui_computer_use_driver as drv

try:
    import bpy
    from bridge import scene as bridge_scene
except ImportError:
    bpy = None
    bridge_scene = None


def _write_solid_rgb_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> None:
    raw = bytearray()
    row = bytes(rgb) * width
    for _ in range(height):
        raw.append(0)
        raw.extend(row)

    def chunk(ctype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b"")
    path.write_bytes(png)


class TestGuiComputerUseDriver(unittest.TestCase):
    def test_rot270_inverse_transform_and_scale_conversion(self):
        ox, oy, ow, oh = drv.map_rot270_box_to_orig(625.0, 430.0, 124.0, 21.0, orig_width=1116.0, scale=2.0)
        self.assertAlmostEqual(ox, 890.5, places=2)
        self.assertAlmostEqual(oy, 312.5, places=2)
        self.assertAlmostEqual(ow, 10.5, places=2)
        self.assertAlmostEqual(oh, 62.0, places=2)
        self.assertEqual(drv.screenshot_px_to_window_pt(900.0, 450.0, 1.5), (600, 300))
        with self.assertRaises(ValueError):
            drv.map_rot270_box_to_orig(0, 0, 10, 10, 100, scale=0)
        with self.assertRaises(ValueError):
            drv.screenshot_px_to_window_pt(10, 10, 0)

    def test_word_span_isolation_separates_adjacent_tabs_and_menu_items(self):
        snap = drv.OcrSnapshot(
            width=1116,
            height=759,
            horizontal=(
                drv.OcrLine(
                    "File Edit Render Window",
                    "horizontal",
                    (
                        drv.OcrWord("File", 39.5, 39.5, 18.5, 8.5),
                        drv.OcrWord("Edit", 73.0, 39.5, 20.5, 8.5),
                        drv.OcrWord("Render", 109.0, 39.5, 37.0, 8.5),
                        drv.OcrWord("Window", 160.5, 39.5, 44.5, 8.5),
                    ),
                ),
            ),
            vertical=(
                drv.OcrLine(
                    "Animation MCP Bridge",
                    "vertical",
                    (
                        drv.OcrWord("Animation", 886.5, 237.5, 10.5, 54.0),
                        drv.OcrWord("MCP", 891.0, 312.5, 9.5, 24.5),
                        drv.OcrWord("Bridge", 892.0, 340.5, 9.5, 34.0),
                    ),
                ),
            ),
        )
        tab = drv.find_phrase_matches(snap, "MCP Bridge", orientation="vertical")
        self.assertEqual(len(tab), 1)
        self.assertGreater(tab[0].cy, 330.0)
        self.assertLess(tab[0].cy, 355.0)
        edit = drv.find_phrase_matches(snap, "Edit", orientation="horizontal")
        self.assertEqual(len(edit), 1)
        self.assertAlmostEqual(edit[0].cx, 83.25, places=2)

    def test_exclude_line_substrings_picks_save_preferences_not_auto_save(self):
        snap = drv.OcrSnapshot(
            width=1200,
            height=760,
            horizontal=(
                drv.OcrLine(
                    "Auto -Save Preferences",
                    "horizontal",
                    (
                        drv.OcrWord("Auto", 127.5, 88.5, 25.0, 10.0),
                        drv.OcrWord("-Save", 155.0, 88.5, 28.0, 10.0),
                        drv.OcrWord("Preferences", 186.0, 88.5, 65.0, 10.0),
                    ),
                ),
                drv.OcrLine(
                    "Save Preferences",
                    "horizontal",
                    (
                        drv.OcrWord("Save", 128.0, 115.5, 26.0, 10.0),
                        drv.OcrWord("Preferences", 157.0, 115.5, 65.0, 10.0),
                    ),
                ),
            ),
            vertical=(),
        )
        m = drv.find_phrase_matches(
            snap,
            "Save Preferences",
            orientation="horizontal",
            exclude_line_substrings=("auto", "revert", "load"),
        )
        self.assertEqual(len(m), 1)
        self.assertAlmostEqual(m[0].y, 115.5, places=1)

    def test_token_leak_guard_positive_and_negative_controls(self):
        secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        leaked, detail = drv.check_token_leak("Status: Running\nToken: 0123456789...", secret)
        self.assertFalse(leaked, detail)
        leaked_full, detail_full = drv.check_token_leak(f"Token: {secret}", secret)
        self.assertTrue(leaked_full, detail_full)
        leaked_tail, detail_tail = drv.check_token_leak("Token: 0123456789abcdef...", secret)
        self.assertTrue(leaked_tail, detail_tail)
        # Noisy OCR corrupts chars 10..15 and replaces 0->O, 1->l in the rest of the leaked 64-char token.
        noisy_leak = "Token: 0123456789XXXXXXOl23456789abcdefOl23456789abcdef"
        leaked_noisy, detail_noisy = drv.check_token_leak(noisy_leak, secret)
        self.assertTrue(leaked_noisy, detail_noisy)

    def test_isolated_session_make_env_disables_auto_launch_and_strips_overrides(self):
        with tempfile.TemporaryDirectory(prefix="bmb_env_test_") as td:
            old_vals = {
                k: os.environ.get(k)
                for k in ("BLENDER_MCP_TOKEN", "BLENDER_LAUNCHER", "BLENDER_BRIDGE_SCRIPT", "BLENDER_FACTORY_STARTUP")
            }
            try:
                os.environ["BLENDER_MCP_TOKEN"] = "leaked_static"
                os.environ["BLENDER_LAUNCHER"] = "C:/bogus/launcher.exe"
                os.environ["BLENDER_BRIDGE_SCRIPT"] = "C:/bogus/bridge.py"
                os.environ["BLENDER_FACTORY_STARTUP"] = "true"
                sess = drv.IsolatedBlenderGuiSession(Path(td), drv.DEFAULT_BLENDER, 23456)
                env = sess.make_env()
                self.assertEqual(env["BLENDER_AUTO_LAUNCH"], "none")
                for k in old_vals:
                    self.assertNotIn(k, env)
            finally:
                for k, v in old_vals.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_visual_oracle_rejects_wrong_state_wrong_port_and_token_leak(self):
        ok, checks = drv.run_self_test(sample_image=None)
        self.assertTrue(ok, checks)
        by_name = {c["name"]: c["passed"] for c in checks}
        self.assertTrue(by_name["negative_control_wrong_state_rejected"])
        self.assertTrue(by_name["negative_control_token_leak_rejected"])
        self.assertTrue(by_name["negative_control_wrong_port_rejected"])
        self.assertTrue(by_name["negative_control_stopped_as_running_rejected"])
        self.assertTrue(by_name["foreground_consent_guard"])

    def test_foreground_safety_guard_blocks_without_consent(self):
        client = drv.OrcaComputerClient(drv.DEFAULT_ORCA, app="pid:999999", allow_foreground=False)
        with self.assertRaises(drv.ForegroundPermissionError):
            client.click_xy(10, 10, Path("unused.png"))
        with self.assertRaises(drv.ForegroundPermissionError):
            client.press_key("n", Path("unused.png"))
        with self.assertRaises(drv.ForegroundPermissionError):
            drv.run_gui_journey(
                blender_exe=drv.DEFAULT_BLENDER,
                orca_exe=drv.DEFAULT_ORCA,
                mcp_bin=drv.DEFAULT_MCP_BIN,
                out_dir=Path(tempfile.gettempdir()) / "bmb_unused_guard",
                allow_foreground=False,
            )

    def test_png_roi_mae_identical_and_changed(self):
        with tempfile.TemporaryDirectory(prefix="bmb_png_mae_") as td:
            p1 = Path(td) / "a.png"
            p2 = Path(td) / "b.png"
            p3 = Path(td) / "c.png"
            _write_solid_rgb_png(p1, 16, 16, (10, 20, 30))
            _write_solid_rgb_png(p2, 16, 16, (10, 20, 30))
            _write_solid_rgb_png(p3, 16, 16, (60, 70, 80))
            self.assertEqual(drv.compute_png_roi_mae(p1, p2), 0.0)
            self.assertEqual(drv.compute_png_roi_mae(p1, p3, roi=(2, 2, 10, 10)), 50.0)

    @unittest.skipIf(bpy is None, "requires Blender bpy")
    def test_new_scene_preserves_view3d_sidebar_visibility(self):
        v3_areas = [a for a in bpy.context.screen.areas if a.type == "VIEW_3D"]
        self.assertTrue(v3_areas, "expected at least one VIEW_3D area in default screen")
        for area in v3_areas:
            area.spaces.active.show_region_ui = True
        # Back-to-back new_scene calls must both preserve show_region_ui and any pending category.
        bridge_scene._PENDING_PANEL_CATS = ["MCP Bridge"]
        snap1 = bridge_scene._snapshot_view3d_ui()
        self.assertEqual(snap1[0][1], "MCP Bridge")
        res1 = bridge_scene.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        res2 = bridge_scene.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        self.assertTrue(res1.get("new_scene") and res2.get("new_scene"))
        v3_after = [a for a in bpy.context.screen.areas if a.type == "VIEW_3D"]
        self.assertTrue(v3_after)
        self.assertTrue(
            all(a.spaces.active.show_region_ui for a in v3_after),
            "scene_manage new_scene collapsed View3D Sidebar (show_region_ui reset to False)",
        )


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestGuiComputerUseDriver)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
