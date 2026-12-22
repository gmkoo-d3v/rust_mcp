"""Cross-platform policy tests for platform_compat, security, transport, and VSE encoders.

Run: blender --background --factory-startup --python python/tests/test_cross_platform_compat.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import bpy  # noqa: F401
import blender_mcp_bridge as bmb  # noqa: E402
from bridge import platform_compat, security, transport, vse  # noqa: E402


class TestPlatformPolicies(unittest.TestCase):
    def test_default_blender_executable_per_os(self):
        win_default = platform_compat._windows_path(
            platform_compat.DEFAULT_WINDOWS_BLENDER_EXECUTABLE
        )
        found = platform_compat._default_blender_executable_for(
            "windows",
            r"C:\Tools;C:\Blender",
            None,
            lambda p: p.as_posix() in {"C:/Program Files/Blender Foundation/Blender 5.2/blender.exe"},
        )
        self.assertEqual(found.as_posix(), win_default.as_posix())

        from_path = platform_compat._default_blender_executable_for(
            "windows",
            r"C:\Tools;C:\Blender",
            None,
            lambda p: p.as_posix() == "C:/Blender/blender.exe",
        )
        self.assertEqual(from_path.as_posix(), "C:/Blender/blender.exe")

        win_fallback = platform_compat._default_blender_executable_for(
            "windows", r"C:\Tools", None, lambda p: False
        )
        self.assertEqual(win_fallback.as_posix(), win_default.as_posix())

        mac_default = "/Applications/Blender.app/Contents/MacOS/Blender"
        mac = platform_compat._default_blender_executable_for(
            "macos", None, None, lambda p: p.as_posix() == mac_default
        )
        self.assertEqual(mac.as_posix(), mac_default)

        mac_user = platform_compat._default_blender_executable_for(
            "macos",
            None,
            "/Users/alice",
            lambda p: p.as_posix()
            == "/Users/alice/Applications/Blender.app/Contents/MacOS/Blender",
        )
        self.assertEqual(
            mac_user.as_posix(),
            "/Users/alice/Applications/Blender.app/Contents/MacOS/Blender",
        )

        mac_path = platform_compat._default_blender_executable_for(
            "macos",
            "/opt/homebrew/bin:/usr/local/bin",
            "/Users/alice",
            lambda p: p.as_posix() == "/opt/homebrew/bin/blender",
        )
        self.assertEqual(mac_path.as_posix(), "/opt/homebrew/bin/blender")

        mac_fallback = platform_compat._default_blender_executable_for(
            "macos", "/none", None, lambda p: False
        )
        self.assertEqual(mac_fallback.as_posix(), mac_default)

        linux_path = platform_compat._default_blender_executable_for(
            "linux",
            "/home/alice/bin:/usr/bin",
            None,
            lambda p: p.as_posix() == "/home/alice/bin/blender",
        )
        self.assertEqual(linux_path.as_posix(), "/home/alice/bin/blender")

        linux_fixed = platform_compat._default_blender_executable_for(
            "linux", "/none", None, lambda p: p.as_posix() == "/snap/bin/blender"
        )
        self.assertEqual(linux_fixed.as_posix(), "/snap/bin/blender")

        linux_fallback = platform_compat._default_blender_executable_for(
            "linux", "/none", None, lambda p: False
        )
        self.assertEqual(linux_fallback.as_posix(), "blender")

    def test_default_instance_file_per_os(self):
        temp = Path("/tmp/fallback")
        instance_file = lambda os_name, env: platform_compat._default_instance_file_for(  # noqa: E731
            os_name, env.get, temp
        )
        self.assertEqual(
            instance_file("windows", {"LOCALAPPDATA": "C:/Users/alice/AppData/Local"}).as_posix(),
            "C:/Users/alice/AppData/Local/rust-blender-mcp/instance.json",
        )
        self.assertEqual(
            instance_file("windows", {}).as_posix(),
            "/tmp/fallback/rust-blender-mcp/instance.json",
        )
        self.assertEqual(
            instance_file("macos", {"HOME": "/Users/alice"}).as_posix(),
            "/Users/alice/Library/Caches/rust-blender-mcp/instance.json",
        )
        self.assertEqual(
            instance_file("macos", {}).as_posix(),
            "/tmp/fallback/rust-blender-mcp/instance.json",
        )
        self.assertEqual(
            instance_file(
                "linux", {"XDG_STATE_HOME": "/state", "HOME": "/home/alice"}
            ).as_posix(),
            "/state/rust-blender-mcp/instance.json",
        )
        self.assertEqual(
            instance_file("linux", {"HOME": "/home/alice"}).as_posix(),
            "/home/alice/.local/state/rust-blender-mcp/instance.json",
        )
        self.assertEqual(
            instance_file("linux", {"XDG_RUNTIME_DIR": "/run/user/1000"}).as_posix(),
            "/run/user/1000/rust-blender-mcp/instance.json",
        )
        self.assertEqual(
            instance_file("linux", {}).as_posix(),
            "/tmp/fallback/rust-blender-mcp/instance.json",
        )

    def test_addon_target_layouts_per_os(self):
        env = {
            "APPDATA": "C:/Users/alice/AppData/Roaming",
            "HOME": "/Users/alice",
            "XDG_CONFIG_HOME": "/home/alice/.config",
        }
        self.assertEqual(
            platform_compat._default_addon_target_for("windows", env.get).as_posix(),
            "C:/Users/alice/AppData/Roaming/Blender Foundation/Blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        self.assertEqual(
            platform_compat._default_addon_target_for("macos", env.get).as_posix(),
            "/Users/alice/Library/Application Support/Blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        self.assertEqual(
            platform_compat._default_addon_target_for("linux", env.get).as_posix(),
            "/home/alice/.config/blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        self.assertEqual(
            platform_compat._default_addon_target_for(
                "linux", {"HOME": "/home/alice"}.get
            ).as_posix(),
            "/home/alice/.config/blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        self.assertEqual(
            platform_compat._default_addon_target_for(
                "linux", {"BLENDER_USER_SCRIPTS": "/custom/scripts"}.get
            ).as_posix(),
            "/custom/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        self.assertEqual(
            platform_compat._default_addon_target_for(
                "windows", lambda _key: None, base=Path("/base")
            ).as_posix(),
            "/base/Blender Foundation/Blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        with self.assertRaises(RuntimeError):
            platform_compat._default_addon_target_for("windows", {}.get)

    def test_split_roots_env_platform_delimiters(self):
        win = platform_compat._split_roots_env_for("windows", r"C:\work;C:\out; ")
        self.assertEqual([p.as_posix() for p in win], ["C:/work", "C:/out"])
        self.assertEqual(
            len(platform_compat._split_roots_env_for("windows", r"C:\work:C:\out")), 1
        )
        posix = platform_compat._split_roots_env_for("linux", "/work:/out;/legacy")
        self.assertEqual([p.as_posix() for p in posix], ["/work", "/out;/legacy"])
        macos = platform_compat._split_roots_env_for(
            "macos", "/Users/alice/My;Projects:/opt/blender"
        )
        self.assertEqual(
            [p.as_posix() for p in macos],
            ["/Users/alice/My;Projects", "/opt/blender"],
        )
        self.assertEqual(
            [p.as_posix() for p in platform_compat._split_roots_env_for("macos", "/Users/a:/Users/b")],
            ["/Users/a", "/Users/b"],
        )
        self.assertEqual(
            platform_compat._join_roots_env_for("linux", [Path("/work"), Path("/out")]),
            "/work:/out",
        )

    def test_env_values_are_trimmed_consistently(self):
        self.assertEqual(
            platform_compat._default_addon_target_for(
                "linux", {"BLENDER_USER_SCRIPTS": "  /custom/scripts  "}.get
            ).as_posix(),
            "/custom/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        self.assertEqual(
            platform_compat._default_addon_target_for(
                "linux", {"BLENDER_USER_SCRIPTS": "   ", "HOME": " /home/alice "}.get
            ).as_posix(),
            "/home/alice/.config/blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py",
        )
        win_fonts = platform_compat._vse_system_font_candidates_for("windows", "  DEFAULT  ")
        self.assertTrue(win_fonts[0].as_posix().endswith("C:/Windows/Fonts/malgun.ttf"))
        linux_fonts = platform_compat._vse_system_font_candidates_for(
            "linux", "sans", "  /home/alice  "
        )
        self.assertIn(
            "/home/alice/.local/share/fonts/DejaVuSans.ttf",
            [p.as_posix() for p in linux_fonts],
        )
        mac_fonts = platform_compat._vse_system_font_candidates_for("macos", "default", "   ")
        self.assertEqual(
            len(mac_fonts), len(platform_compat._MACOS_FONT_PATHS["default"])
        )

    def test_ascii_case_helpers_match_rust(self):
        self.assertEqual(platform_compat.ascii_lower("ÄBC"), "Äbc")
        self.assertEqual(platform_compat.ascii_upper("äbc"), "äBC")

    def test_is_blender_config_dir_blocks_all_platforms(self):
        blocked = [
            ("users", "alice", "appdata", "roaming", "blender foundation", "blender", "5.2", "config"),
            ("users", "alice", "library", "application support", "blender", "5.2", "config"),
            ("library", "application support", "blender", "config"),
            ("home", "alice", ".config", "blender", "5.2", "config"),
            (".config", "blender", "custom", "config"),
            ("home", "alice", "blender", "5.2", "config"),
        ]
        for parts in blocked:
            self.assertTrue(platform_compat.is_blender_config_dir(parts), parts)
        allowed = [
            ("users", "alice", "config", "blender foundation", "project"),
            ("home", "alice", "config", "blender", "5.2", "project"),
            ("home", "alice", "blender", "5.2", "scripts"),
        ]
        for parts in allowed:
            self.assertFalse(platform_compat.is_blender_config_dir(parts), parts)

    def test_cycles_gpu_backends_per_os(self):
        self.assertEqual(platform_compat._cycles_gpu_backends_for("macos"), ("METAL",))
        for os_name in ("windows", "linux"):
            self.assertEqual(
                platform_compat._cycles_gpu_backends_for(os_name),
                ("OPTIX", "CUDA", "HIP", "ONEAPI"),
            )
        self.assertEqual(platform_compat.cycles_gpu_backends(), platform_compat._cycles_gpu_backends_for(platform_compat.current_os()))

    def test_vse_encoder_probe_order_per_os(self):
        self.assertEqual(
            platform_compat._vse_encoder_probe_order_for("macos"),
            ("h264_videotoolbox", "libx264"),
        )
        self.assertEqual(
            platform_compat._vse_encoder_probe_order_for("windows"),
            ("h264_nvenc", "h264_amf", "h264_qsv", "libx264"),
        )
        self.assertEqual(
            platform_compat._vse_encoder_probe_order_for("linux"),
            ("h264_nvenc", "h264_vaapi", "h264_qsv", "libx264"),
        )

    def test_vse_font_candidates_cover_universal_tokens(self):
        win_default = platform_compat._vse_system_font_candidates_for("windows", "default")
        self.assertTrue(win_default)
        self.assertTrue(win_default[0].as_posix().endswith("C:/Windows/Fonts/malgun.ttf"))
        win_malgun = platform_compat._vse_system_font_candidates_for("windows", "malgun")
        self.assertTrue(win_malgun[0].as_posix().endswith("C:/Windows/Fonts/malgun.ttf"))

        mac_default = [
            p.as_posix()
            for p in platform_compat._vse_system_font_candidates_for("macos", "default")
        ]
        self.assertIn("/System/Library/Fonts/AppleSDGothicNeo.ttc", mac_default)
        self.assertIn("/System/Library/Fonts/Supplemental/AppleGothic.ttf", mac_default)
        mac_sans = [
            p.as_posix()
            for p in platform_compat._vse_system_font_candidates_for("macos", "sans")
        ]
        self.assertIn("/System/Library/Fonts/Helvetica.ttc", mac_sans)
        mac_serif = [
            p.as_posix()
            for p in platform_compat._vse_system_font_candidates_for("macos", "serif")
        ]
        self.assertTrue(any("Times" in p for p in mac_serif))
        mac_mono = [
            p.as_posix()
            for p in platform_compat._vse_system_font_candidates_for("macos", "mono")
        ]
        self.assertTrue(any("Menlo" in p or "SFNSMono" in p for p in mac_mono))

        linux_default = [
            p.as_posix()
            for p in platform_compat._vse_system_font_candidates_for("linux", "default")
        ]
        self.assertTrue(any(p.startswith("/usr/share/fonts/") for p in linux_default))
        self.assertTrue(any("NotoSansCJK" in p for p in linux_default))
        self.assertTrue(any("DejaVuSans.ttf" in p for p in linux_default))
        linux_mono = [
            p.as_posix()
            for p in platform_compat._vse_system_font_candidates_for("linux", "mono")
        ]
        self.assertTrue(any("DejaVuSansMono.ttf" in p for p in linux_mono))
        for token in platform_compat.VSE_FONT_TOKENS:
            self.assertIsInstance(
                platform_compat._vse_system_font_candidates_for("linux", token), list
            )

    def test_default_mcp_binary_prefers_debug_then_release_then_legacy(self):
        root = Path("/repo")
        win_candidates = platform_compat._mcp_binary_candidates_for("windows", root)
        self.assertEqual(
            [p.as_posix() for p in win_candidates[:4]],
            [
                "/repo/target/debug/blender-mcp.exe",
                "/repo/target/debug/blender-mcp",
                "/repo/target/release/blender-mcp.exe",
                "/repo/target/release/blender-mcp",
            ],
        )
        self.assertIn(
            "/repo/target/x86_64-pc-windows-gnu/debug/blender-mcp.exe",
            [p.as_posix() for p in win_candidates],
        )
        win_release = platform_compat._mcp_binary_candidates_for(
            "windows", root, prefer_release=True
        )
        self.assertEqual(
            [p.as_posix() for p in win_release[:2]],
            [
                "/repo/target/release/blender-mcp.exe",
                "/repo/target/release/blender-mcp",
            ],
        )
        for os_name in ("linux", "macos"):
            for prefer_release in (False, True):
                candidates = platform_compat._mcp_binary_candidates_for(
                    os_name, root, prefer_release=prefer_release
                )
                expected = (
                    ["/repo/target/release/blender-mcp", "/repo/target/debug/blender-mcp"]
                    if prefer_release
                    else ["/repo/target/debug/blender-mcp", "/repo/target/release/blender-mcp"]
                )
                self.assertEqual([p.as_posix() for p in candidates], expected)
                self.assertFalse(
                    any(
                        p.suffix == ".exe" or "x86_64-pc-windows-gnu" in p.as_posix()
                        for p in candidates
                    ),
                    candidates,
                )

    def test_default_mcp_binary_uses_fresh_debug_build_by_default(self):
        tmp = Path(tempfile.mkdtemp(prefix="bmb_mcp_bin_"))
        try:
            repo = tmp / "repo"
            debug_bin = repo / "target" / "debug" / "blender-mcp"
            release_bin = repo / "target" / "release" / "blender-mcp"
            debug_bin.parent.mkdir(parents=True)
            release_bin.parent.mkdir(parents=True)
            debug_bin.write_bytes(b"debug")
            release_bin.write_bytes(b"release")
            with mock.patch.object(platform_compat, "current_os", return_value="linux"):
                self.assertEqual(platform_compat.default_mcp_binary(repo), debug_bin)
                self.assertEqual(
                    platform_compat.default_mcp_binary(repo, prefer_release=True), release_bin
                )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestSecurityCrossPlatform(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_xplat_"))
        self._old_roots = os.environ.get("BLENDER_MCP_ROOTS")
        self._old_instance = os.environ.get("BLENDER_MCP_INSTANCE_FILE")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")

    def tearDown(self):
        for key, old in (
            ("BLENDER_MCP_ROOTS", self._old_roots),
            ("BLENDER_MCP_INSTANCE_FILE", self._old_instance),
        ):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_configured_roots_uses_host_delimiter(self):
        second = self.tmp / "second"
        second.mkdir()
        sep = ";" if sys.platform == "win32" else ":"
        os.environ["BLENDER_MCP_ROOTS"] = f"{self.tmp}{sep}{second}"
        roots = security.configured_roots()
        self.assertEqual(len(roots), 2)
        self.assertEqual(roots[0], self.tmp)
        self.assertEqual(roots[1], second)

    def test_blend_config_dirs_blocked_on_all_platform_layouts(self):
        for parts in (
            ("Blender Foundation", "Blender", "5.2", "config"),
            ("Library", "Application Support", "Blender", "5.2", "config"),
            (".config", "blender", "5.2", "config"),
            ("blender", "5.2", "config"),
        ):
            target = self.tmp.joinpath(*parts, "x.blend")
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb.validate_safe_blend_path(str(target))
            self.assertEqual(ctx.exception.code, "UNAUTHORIZED", parts)

    def test_linux_root_prefix_comparison_is_case_sensitive(self):
        for platform_name in ("linux", "darwin"):
            with mock.patch.object(security.sys, "platform", platform_name):
                upper = security._root_prefix_parts(Path("/allowed/Dir/file.png"))
                lower = security._root_prefix_parts(Path("/allowed/dir/file.png"))
                self.assertNotEqual(upper, lower, platform_name)
                dotted = security._root_prefix_parts(Path("/tmp/work/allowed./file.png"))
                plain = security._root_prefix_parts(Path("/tmp/work/allowed/file.png"))
                self.assertNotEqual(dotted, plain, platform_name)
                spaced = security._root_prefix_parts(Path("/tmp/work/allowed /file.png"))
                self.assertNotEqual(spaced, plain, platform_name)
        with mock.patch.object(security.sys, "platform", "win32"):
            upper = security._root_prefix_parts(Path("/allowed/Dir/file.png"))
            lower = security._root_prefix_parts(Path("/allowed/dir/file.png"))
            self.assertEqual(upper, lower)
            dotted = security._root_prefix_parts(Path("/tmp/work/allowed./file.png"))
            plain = security._root_prefix_parts(Path("/tmp/work/allowed/file.png"))
            self.assertEqual(dotted, plain)
            spaced = security._root_prefix_parts(Path("/tmp/work/allowed /file.png"))
            self.assertEqual(spaced, plain)

    def test_macos_case_differing_sibling_cannot_escape_root(self):
        root = self.tmp / "Allowed"
        target = self.tmp / "allowed" / "x.png"
        with mock.patch.object(security.sys, "platform", "darwin"), \
             mock.patch.object(security, "configured_roots", return_value=[root]):
            with self.assertRaises(bmb.BridgeError) as ctx:
                security.validate_safe_path(str(target))
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")

    def test_windows_rejects_resolved_trailing_dot_component(self):
        raw = str(self.tmp / "link" / "x.png")
        resolved = str(self.tmp / "allowed." / "x.png")
        with mock.patch.object(security.sys, "platform", "win32"), \
             mock.patch.object(security, "configured_roots", return_value=[self.tmp]), \
             mock.patch.object(security.os.path, "realpath", return_value=resolved), \
             mock.patch.object(security.os.path, "abspath", side_effect=lambda p: p):
            with self.assertRaises(bmb.BridgeError) as ctx:
                security.validate_safe_path(raw)
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    def test_windows_trailing_dot_input_component_still_rejected(self):
        target = str(self.tmp) + os.sep + "allowed." + os.sep + "x.png"
        with mock.patch.object(security.sys, "platform", "win32"), \
             mock.patch.object(security, "configured_roots", return_value=[self.tmp]):
            with self.assertRaises(bmb.BridgeError) as ctx:
                security.validate_safe_path(target)
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")


    def test_c1_control_characters_are_rejected_like_rust(self):
        for ch in ("\x7f", "\x80", "\x85", "\x9f"):
            with self.subTest(ch=hex(ord(ch))):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.validate_safe_path(str(self.tmp / f"a{ch}b.png"))
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    def test_windows_verbatim_prefix_inside_root_is_allowed(self):
        if sys.platform != "win32":
            self.skipTest("Windows verbatim prefix semantics")
        target = self.tmp / "ok.png"
        for prefix in ("\\\\?\\", "//?/"):
            with self.subTest(prefix=prefix):
                raw = prefix + str(target)
                resolved = security.validate_safe_path(raw)
                self.assertEqual(resolved, target)

    def test_windows_verbatim_prefixed_root_is_accepted(self):
        if sys.platform != "win32":
            self.skipTest("Windows verbatim prefix semantics")
        target = self.tmp / "ok.png"
        os.environ["BLENDER_MCP_ROOTS"] = "\\\\?\\" + str(self.tmp)
        resolved = security.validate_safe_path(str(target))
        self.assertEqual(resolved, target)

    def test_windows_reparse_point_attribute_detected_without_isjunction(self):
        with mock.patch.object(security.sys, "platform", "win32"), \
             mock.patch.object(security.os.path, "islink", return_value=False), \
             mock.patch.object(security.os.path, "isjunction", None, create=True), \
             mock.patch.object(
                 security.os,
                 "lstat",
                 return_value=types.SimpleNamespace(st_file_attributes=0x0400),
             ):
            self.assertTrue(security._is_reparse_or_symlink(Path("reparse-point")))
        with mock.patch.object(security.sys, "platform", "win32"), \
             mock.patch.object(security.os.path, "islink", return_value=False), \
             mock.patch.object(security.os.path, "isjunction", None, create=True), \
             mock.patch.object(
                 security.os,
                 "lstat",
                 return_value=types.SimpleNamespace(st_file_attributes=0),
             ):
            self.assertFalse(security._is_reparse_or_symlink(Path("plain-dir")))
        with mock.patch.object(security.sys, "platform", "win32"), \
             mock.patch.object(security.os.path, "islink", return_value=False), \
             mock.patch.object(security.os.path, "isjunction", None, create=True), \
             mock.patch.object(security.os, "lstat", return_value=types.SimpleNamespace()):
            self.assertFalse(security._is_reparse_or_symlink(Path("no-attrs")))
        with mock.patch.object(security.sys, "platform", "win32"), \
             mock.patch.object(security.os.path, "islink", return_value=False), \
             mock.patch.object(security.os.path, "isjunction", None, create=True), \
             mock.patch.object(security.os, "lstat", side_effect=OSError("missing")):
            self.assertFalse(security._is_reparse_or_symlink(Path("missing")))

    def test_windows_drive_relative_paths_resolve_against_cwd_and_reject_outside_root(self):
        if sys.platform != "win32":
            self.skipTest("Windows drive-relative semantics")
        for raw in ("C:drive_relative_probe.png", "C:drive_relative_probe.blend"):
            with self.subTest(raw=raw):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    security.validate_safe_path(raw)
                self.assertEqual(ctx.exception.code, "UNAUTHORIZED")

    def _make_dangling_chain(self, root: Path, count: int) -> Path:
        links = []
        if sys.platform == "win32":
            target_dir = root / "target_dir"
            target_dir.mkdir()
            prev = target_dir
            for i in range(count):
                link = root / f"l{i}"
                proc = subprocess.run(
                    ["cmd", "/C", "mklink", "/J", str(link), str(prev)],
                    capture_output=True,
                    text=True,
                    errors="replace",
                )
                if proc.returncode != 0:
                    self.skipTest(f"mklink /J unavailable: {proc.stderr.strip()}")
                links.append(link)
                prev = link
            target_dir.rmdir()
            self.addCleanup(
                lambda: [os.rmdir(link) for link in reversed(links) if os.path.lexists(link)]
            )
        else:
            target = root / "target_missing.png"
            prev = target
            for i in range(count):
                link = root / f"l{i}"
                os.symlink(prev.name, link)
                links.append(link)
                prev = link
        return links[-1]

    def test_symlink_chain_depth_limit_matches_rust_max_link_depth(self):
        root16 = self.tmp / "chain16"
        root16.mkdir()
        link16 = self._make_dangling_chain(root16, 16)
        resolved = security.validate_safe_path(str(link16 / "pwn.png"))
        self.assertTrue(str(resolved).startswith(str(self.tmp)), resolved)

        root17 = self.tmp / "chain17"
        root17.mkdir()
        link17 = self._make_dangling_chain(root17, 17)
        with self.assertRaises(bmb.BridgeError) as ctx:
            security.validate_safe_path(str(link17 / "pwn.png"))
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    def test_circular_symlink_is_rejected_like_rust(self):
        if sys.platform == "win32":
            self.skipTest("POSIX symlink loop semantics")
        a = self.tmp / "loop_a.png"
        b = self.tmp / "loop_b.png"
        os.symlink("loop_b.png", a)
        os.symlink("loop_a.png", b)
        with self.assertRaises(bmb.BridgeError) as ctx:
            security.validate_safe_path(str(a))
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    def test_symlinked_parent_relative_dotdot_escape_is_rejected(self):
        allowed = self.tmp / "allowed"
        outside_sub = self.tmp / "outside" / "sub"
        allowed.mkdir()
        outside_sub.mkdir(parents=True)
        dir_link = allowed / "dir"
        os.environ["BLENDER_MCP_ROOTS"] = str(allowed)
        if sys.platform == "win32":
            proc = subprocess.run(
                ["cmd", "/C", "mklink", "/J", str(dir_link), str(outside_sub)],
                capture_output=True,
                text=True,
                errors="replace",
            )
            if proc.returncode != 0:
                self.skipTest(f"mklink /J unavailable: {proc.stderr.strip()}")
            bounce = outside_sub / "bounce"
            real_is_reparse = security._is_reparse_or_symlink
            real_readlink = os.readlink

            def fake_is_reparse(p):
                return p.name == bounce.name or real_is_reparse(p)

            def fake_readlink(p):
                if Path(p).name == bounce.name:
                    return "../evil_missing.png"
                return real_readlink(p)

            try:
                with mock.patch.object(security, "_is_reparse_or_symlink", side_effect=fake_is_reparse), \
                     mock.patch.object(security.os, "readlink", side_effect=fake_readlink):
                    with self.assertRaises(bmb.BridgeError) as ctx:
                        security.validate_safe_path(str(dir_link / "bounce"))
                self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
            finally:
                os.rmdir(dir_link)
        else:
            os.symlink(outside_sub, dir_link)
            bounce = outside_sub / "bounce"
            os.symlink("../evil_missing.png", bounce)
            with self.assertRaises(bmb.BridgeError) as ctx:
                security.validate_safe_path(str(dir_link / "bounce"))
            self.assertEqual(ctx.exception.code, "UNAUTHORIZED")

    def test_resolved_blend_name_with_trailing_dot_rejected_on_posix(self):
        if sys.platform == "win32":
            self.skipTest("Windows resolved trailing dot is rejected by validate_safe_path")
        target = self.tmp / "target.blend."
        link = self.tmp / "link.blend"
        os.symlink("target.blend.", link)
        with self.assertRaises(bmb.BridgeError) as ctx:
            security.validate_safe_blend_path(str(link))
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")


class TestPosixParentWatchdog(unittest.TestCase):
    def test_hardened_tcp_server_reuse_address_matches_platform(self):
        self.assertEqual(
            transport.HardenedTCPServer.allow_reuse_address,
            sys.platform != "win32",
        )

    def test_non_positive_parent_pid_is_not_alive(self):
        calls = []

        def kill(pid, sig):
            calls.append((pid, sig))

        self.assertFalse(
            transport._posix_parent_alive(0, False, getppid=lambda: 0, kill=kill)
        )
        self.assertFalse(
            transport._posix_parent_alive(-5, True, getppid=lambda: -5, kill=kill)
        )
        self.assertEqual(calls, [])

    def test_reparented_child_is_dead_without_kill_probe(self):
        calls = []

        def kill(_pid, _sig):
            calls.append((_pid, _sig))

        alive = transport._posix_parent_alive(
            100, True, getppid=lambda: 200, kill=kill
        )
        self.assertFalse(alive)
        self.assertEqual(calls, [])

    def test_direct_parent_alive_uses_kill_zero(self):
        calls = []

        def kill(pid, sig):
            calls.append((pid, sig))

        self.assertTrue(
            transport._posix_parent_alive(100, True, getppid=lambda: 100, kill=kill)
        )
        self.assertEqual(calls, [(100, 0)])

    def test_missing_process_is_dead_and_permission_error_is_alive(self):
        def missing(_pid, _sig):
            raise ProcessLookupError

        def denied(_pid, _sig):
            raise PermissionError

        def other(_pid, _sig):
            raise OSError

        self.assertFalse(
            transport._posix_parent_alive(100, False, getppid=lambda: 1, kill=missing)
        )
        self.assertTrue(
            transport._posix_parent_alive(100, False, getppid=lambda: 1, kill=denied)
        )
        self.assertTrue(
            transport._posix_parent_alive(100, False, getppid=lambda: 1, kill=other)
        )


class TestVseEncoderAndFontPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_vse_policy_"))
        self._old_roots = os.environ.get("BLENDER_MCP_ROOTS")
        self._old_instance = os.environ.get("BLENDER_MCP_INSTANCE_FILE")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")

    def tearDown(self):
        for key, old in (
            ("BLENDER_MCP_ROOTS", self._old_roots),
            ("BLENDER_MCP_INSTANCE_FILE", self._old_instance),
        ):
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_encoder_spec_args_table(self):
        nvenc = vse.VSE_ENCODER_SPECS["h264_nvenc"]
        self.assertTrue(nvenc.hardware)
        self.assertEqual(
            nvenc.build_args("p5", 19),
            [
                "-c:v",
                "h264_nvenc",
                "-preset",
                "p5",
                "-tune",
                "hq",
                "-rc",
                "vbr",
                "-cq",
                "19",
                "-b:v",
                "0",
            ],
        )
        vt = vse.VSE_ENCODER_SPECS["h264_videotoolbox"]
        self.assertTrue(vt.hardware)
        self.assertEqual(vt.build_args("p5", 19)[:4], ["-c:v", "h264_videotoolbox", "-q:v", "63"])
        vaapi = vse.VSE_ENCODER_SPECS["h264_vaapi"]
        self.assertEqual(
            vaapi.build_args("p5", 19),
            ["-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi", "-qp", "19"],
        )
        self.assertIsNone(vaapi.pixel_format)
        amf = vse.VSE_ENCODER_SPECS["h264_amf"]
        self.assertEqual(
            amf.build_args("p5", 23),
            ["-c:v", "h264_amf", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23"],
        )
        qsv = vse.VSE_ENCODER_SPECS["h264_qsv"]
        self.assertEqual(qsv.pixel_format, "nv12")
        self.assertEqual(
            qsv.build_args("p5", 20),
            ["-c:v", "h264_qsv", "-global_quality", "20"],
        )
        self.assertEqual(
            qsv.build_args("p5", 0),
            ["-c:v", "h264_qsv", "-global_quality", "1"],
        )
        x264 = vse.VSE_ENCODER_SPECS["libx264"]
        self.assertFalse(x264.hardware)
        self.assertEqual(x264.pixel_format, "yuv420p")
        self.assertEqual(
            x264.build_args("p5", 19), ["-c:v", "libx264", "-preset", "fast", "-crf", "19"]
        )

    def test_vaapi_device_override_and_auto_pick(self):
        self.assertEqual(vse._vse_vaapi_device(environ={}), "/dev/dri/renderD128")
        self.assertEqual(
            vse._vse_vaapi_device(
                environ={"BLENDER_MCP_VAAPI_DEVICE": "  /dev/dri/renderD130  "}
            ),
            "/dev/dri/renderD130",
        )
        dri = self.tmp / "dri"
        dri.mkdir()
        (dri / "card0").write_text("x", encoding="utf-8")
        (dri / "renderD129").write_text("x", encoding="utf-8")
        (dri / "renderD128").write_text("x", encoding="utf-8")
        self.assertEqual(
            vse._vse_vaapi_device(dri_dir=dri, environ={}), str(dri / "renderD128")
        )
        only = self.tmp / "dri_only"
        only.mkdir()
        (only / "renderD130").write_text("x", encoding="utf-8")
        self.assertEqual(
            vse._vse_vaapi_device(dri_dir=only, environ={}), str(only / "renderD130")
        )
        self.assertEqual(
            vse._vse_vaapi_device(dri_dir=self.tmp / "missing", environ={}),
            "/dev/dri/renderD128",
        )

    def test_preflight_pixel_format_matches_encode_command_and_timeout(self):
        ok_proc = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(vse, "_vse_vaapi_device", return_value="/dev/dri/renderD128"), \
             mock.patch.object(vse.subprocess, "run", return_value=ok_proc):
            for encoder in (
                "h264_qsv",
                "h264_nvenc",
                "h264_videotoolbox",
                "h264_amf",
                "libx264",
            ):
                pre = vse._vse_encoder_preflight("/fake/ffmpeg", encoder, "p5", 19)
                expected_fmt = "nv12" if encoder == "h264_qsv" else "yuv420p"
                cmd = pre["command"]
                idx = cmd.index("-pix_fmt")
                self.assertEqual(cmd[idx : idx + 2], ["-pix_fmt", expected_fmt], encoder)
            vaapi = vse._vse_encoder_preflight("/fake/ffmpeg", "h264_vaapi", "p5", 19)
            cmd = vaapi["command"]
            self.assertIn("format=nv12,hwupload", cmd)
            self.assertNotIn("-pix_fmt", cmd)
            dev_idx = cmd.index("-vaapi_device")
            self.assertEqual(
                cmd[dev_idx : dev_idx + 2], ["-vaapi_device", "/dev/dri/renderD128"]
            )
        with mock.patch.object(
            vse.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=120),
        ):
            timed_out = vse._vse_encoder_preflight("/fake/ffmpeg", "h264_nvenc", "p5", 19)
        self.assertFalse(timed_out["ok"])
        with mock.patch.object(vse.subprocess, "run", side_effect=OSError("missing")):
            missing = vse._vse_encoder_preflight("/fake/ffmpeg", "h264_nvenc", "p5", 19)
        self.assertFalse(missing["ok"])

    def test_build_encode_cmd_uses_encoder_pixel_format(self):
        frames = self.tmp / "frames_build"
        frames.mkdir(exist_ok=True)
        rate = vse._vse_rate_fraction(12.0)
        with mock.patch.object(vse, "_vse_vaapi_device", return_value="/dev/dri/renderD128"):
            qsv_cmd = vse._vse_build_encode_cmd(
                "/fake/ffmpeg", frames, None, self.tmp / "qsv.mp4", 12.0, 1,
                "h264_qsv", "p5", 19, rate,
            )
            vaapi_cmd = vse._vse_build_encode_cmd(
                "/fake/ffmpeg", frames, None, self.tmp / "vaapi.mp4", 12.0, 1,
                "h264_vaapi", "p5", 19, rate,
            )
            x264_cmd = vse._vse_build_encode_cmd(
                "/fake/ffmpeg", frames, None, self.tmp / "x264.mp4", 12.0, 1,
                "libx264", "p5", 19, rate,
            )
        idx = qsv_cmd.index("-pix_fmt")
        self.assertEqual(qsv_cmd[idx : idx + 2], ["-pix_fmt", "nv12"])
        self.assertIn("format=nv12,hwupload", vaapi_cmd)
        self.assertNotIn("-pix_fmt", vaapi_cmd)
        idx = x264_cmd.index("-pix_fmt")
        self.assertEqual(x264_cmd[idx : idx + 2], ["-pix_fmt", "yuv420p"])

    def _run_encode(
        self,
        params,
        *,
        listed,
        preflight_ok,
        probe_order=("h264_nvenc", "libx264"),
        probe=None,
    ):
        frames = self.tmp / "frames"
        frames.mkdir(exist_ok=True)
        mp4 = self.tmp / "out.mp4"
        encode_calls = []

        def fake_run(cmd, **_kwargs):
            encode_calls.append(cmd)
            mp4.write_bytes(b"fake-mp4")
            return types.SimpleNamespace(returncode=0, stdout="", stderr=" ".join(cmd))

        with mock.patch.object(vse, "_vse_ffmpeg_tools", return_value=("/fake/ffmpeg", None)), \
             mock.patch.object(vse, "_vse_ffmpeg_has_encoder", side_effect=lambda _f, enc: (enc in listed, " ".join(listed))), \
             mock.patch.object(vse, "_vse_encoder_preflight", side_effect=lambda _f, enc, _p, _c: {"ok": preflight_ok(enc), "encoder": enc, "command": [], "stderr_tail": ""}), \
             mock.patch.object(vse, "_vse_ffprobe", return_value=probe), \
             mock.patch.object(vse.platform_compat, "vse_encoder_probe_order", return_value=tuple(probe_order)), \
             mock.patch.object(vse.subprocess, "run", side_effect=fake_run):
            try:
                result = vse._vse_encode(frames, None, mp4, 12.0, 1, params)
            except bmb.BridgeError as exc:
                return None, exc, encode_calls
            return result, None, encode_calls

    def test_explicit_encoder_never_falls_back_on_preflight_failure(self):
        result, exc, calls = self._run_encode(
            {"encoder": "h264_nvenc", "preset": "p5", "cq": 19},
            listed={"h264_nvenc", "libx264"},
            preflight_ok=lambda enc: enc != "h264_nvenc",
        )
        self.assertIsNone(result)
        self.assertIsNotNone(exc)
        self.assertEqual(exc.code, "UNSUPPORTED")
        self.assertEqual(calls, [])

    def test_explicit_encoder_never_falls_back_when_not_listed(self):
        result, exc, calls = self._run_encode(
            {"encoder": "h264_videotoolbox", "preset": "p5", "cq": 19},
            listed={"h264_nvenc", "libx264"},
            preflight_ok=lambda _enc: True,
        )
        self.assertIsNone(result)
        self.assertEqual(exc.code, "UNSUPPORTED")
        self.assertEqual(calls, [])

    def test_unknown_encoder_is_rejected_before_ffmpeg(self):
        result, exc, calls = self._run_encode(
            {"encoder": "bogus_codec"},
            listed={"h264_nvenc", "libx264"},
            preflight_ok=lambda _enc: True,
        )
        self.assertIsNone(result)
        self.assertEqual(exc.code, "UNSUPPORTED")
        self.assertEqual(calls, [])

    def test_auto_probes_hardware_then_libx264_fallback(self):
        result, exc, calls = self._run_encode(
            {"encoder": "auto", "preset": "p5", "cq": 19},
            listed={"h264_nvenc", "libx264"},
            preflight_ok=lambda enc: enc == "libx264",
        )
        self.assertIsNone(exc)
        self.assertEqual(result["encoder"], "libx264")
        self.assertFalse(result["hardware_accelerated"])
        self.assertEqual(len(calls), 1)
        self.assertIn("libx264", calls[0])
        stages = [(a["encoder"], a["stage"], a["ok"]) for a in result["encoder_attempts"]]
        self.assertEqual(
            stages, [("h264_nvenc", "preflight", False), ("libx264", "preflight", True)]
        )

    def test_auto_selects_first_hardware_encoder(self):
        result, exc, calls = self._run_encode(
            {"encoder": "auto", "preset": "p5", "cq": 19},
            listed={"h264_nvenc", "libx264"},
            preflight_ok=lambda _enc: True,
        )
        self.assertIsNone(exc)
        self.assertEqual(result["encoder"], "h264_nvenc")
        self.assertTrue(result["hardware_accelerated"])
        self.assertEqual(len(calls), 1)

    def test_auto_libx264_fallback_sets_cpu_fallback_and_verifies_probe(self):
        probe = {"streams": [{"codec_type": "video", "codec_name": "h264"}]}
        result, exc, _calls = self._run_encode(
            {"encoder": "auto", "preset": "p5", "cq": 19},
            listed={"h264_nvenc", "libx264"},
            preflight_ok=lambda enc: enc == "libx264",
            probe=probe,
        )
        self.assertIsNone(exc)
        self.assertEqual(result["encoder"], "libx264")
        self.assertTrue(result["cpu_fallback"])
        self.assertFalse(result["intel_fallback"])
        self.assertTrue(result["encoder_verified"])

    def test_auto_qsv_selection_sets_intel_fallback(self):
        probe = {"streams": [{"codec_type": "video", "codec_name": "h264"}]}
        result, exc, _calls = self._run_encode(
            {"encoder": "auto", "preset": "p5", "cq": 19},
            listed={"h264_nvenc", "h264_qsv", "libx264"},
            preflight_ok=lambda enc: enc == "h264_qsv",
            probe_order=("h264_nvenc", "h264_qsv", "libx264"),
            probe=probe,
        )
        self.assertIsNone(exc)
        self.assertEqual(result["encoder"], "h264_qsv")
        self.assertTrue(result["intel_fallback"])
        self.assertFalse(result["cpu_fallback"])
        self.assertTrue(result["encoder_verified"])

    def test_explicit_encoder_has_no_fallback_flags(self):
        probe = {"streams": [{"codec_type": "video", "codec_name": "h264"}]}
        result, exc, _calls = self._run_encode(
            {"encoder": "libx264", "preset": "p5", "cq": 19},
            listed={"h264_nvenc", "libx264"},
            preflight_ok=lambda _enc: True,
            probe=probe,
        )
        self.assertIsNone(exc)
        self.assertFalse(result["cpu_fallback"])
        self.assertFalse(result["intel_fallback"])
        self.assertTrue(result["encoder_verified"])

    def test_encoder_verified_uses_ffprobe_not_log_name(self):
        probe = {"streams": [{"codec_type": "video", "codec_name": "h264"}]}
        result, exc, _calls = self._run_encode(
            {"encoder": "h264_videotoolbox", "preset": "p5", "cq": 19},
            listed={"h264_videotoolbox"},
            preflight_ok=lambda _enc: True,
            probe=probe,
        )
        self.assertIsNone(exc)
        self.assertTrue(result["encoder_verified"])
        bad_probe = {"streams": [{"codec_type": "video", "codec_name": "vp9"}]}
        result2, exc2, _calls = self._run_encode(
            {"encoder": "h264_vaapi", "preset": "p5", "cq": 19},
            listed={"h264_vaapi"},
            preflight_ok=lambda _enc: True,
            probe=bad_probe,
        )
        self.assertIsNone(exc2)
        self.assertFalse(result2["encoder_verified"])

    def test_default_font_token_falls_back_to_builtin_when_no_system_font(self):
        with mock.patch.object(vse.platform_compat, "resolve_vse_font_path", return_value=None):
            self.assertIsNone(vse._vse_font("default"))
            with self.assertRaises(bmb.BridgeError) as ctx:
                vse._vse_font("malgun")
            self.assertEqual(ctx.exception.code, "NOT_FOUND")

    def test_fc_match_rejects_non_truetype_fonts_and_apple_gothic(self):
        ttf = self.tmp / "font.ttf"
        ttf.write_bytes(b"fake-font")
        with mock.patch.object(platform_compat, "current_os", return_value="linux"), \
             mock.patch.object(platform_compat.shutil, "which", return_value="/usr/bin/fc-match"):
            for output in (
                "/usr/share/fonts/X11/misc/font.pcf.gz\n",
                "/usr/share/fonts/type1/font.pfb\n",
                "/usr/share/fonts/misc/font.bdf\n",
            ):
                proc = types.SimpleNamespace(returncode=0, stdout=output, stderr="")
                with mock.patch.object(platform_compat.subprocess, "run", return_value=proc):
                    self.assertIsNone(platform_compat.fc_match_font("default"), output)
            proc = types.SimpleNamespace(returncode=0, stdout=f"{ttf}\n", stderr="")
            with mock.patch.object(platform_compat.subprocess, "run", return_value=proc) as run:
                self.assertEqual(platform_compat.fc_match_font("default"), ttf)
                run.assert_called_once()
            with mock.patch.object(platform_compat.subprocess, "run", return_value=proc) as run:
                self.assertIsNone(platform_compat.fc_match_font("apple_gothic"))
                run.assert_not_called()

    def test_resolve_vse_font_path_requires_regular_file(self):
        fake_dir = self.tmp / "dir.ttf"
        fake_dir.mkdir()
        with mock.patch.object(platform_compat, "vse_system_font_candidates", return_value=[fake_dir]), \
             mock.patch.object(platform_compat, "fc_match_font", return_value=None):
            self.assertIsNone(platform_compat.resolve_vse_font_path("default"))

    def test_font_rejects_non_string_and_empty_values(self):
        for bad in (None, False, 0, "", "   ", [], {}):
            with self.subTest(bad=bad):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    vse._vse_font(bad)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    def test_font_accepts_uppercase_relative_extension_path(self):
        source = platform_compat.resolve_vse_font_path("default")
        if source is None:
            self.skipTest("no system font available")
        target = self.tmp / "FONT.TTF"
        shutil.copy2(source, target)
        font = vse._vse_font("FONT.TTF")
        self.assertIsNotNone(font)
        self.assertEqual(Path(bpy.path.abspath(font.filepath)).name, "FONT.TTF")

    def test_subtitle_without_system_font_uses_builtin_font(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.handle_vse_edit(
            None,
            {"action": "setup", "scene_name": "XPlatVSE", "reset": True, "frame_end": 24},
        )
        with mock.patch.object(vse.platform_compat, "resolve_vse_font_path", return_value=None):
            res = bmb.handle_vse_edit(
                None,
                {
                    "action": "subtitle",
                    "scene_name": "XPlatVSE",
                    "items": [
                        {
                            "text": "fallback",
                            "name": "Sub_Builtin",
                            "channel": 1,
                            "timeline_start": 1,
                            "duration_frames": 4,
                        }
                    ],
                },
            )
        self.assertEqual(res["items"][0]["text"], "fallback")
        strip = bpy.data.scenes["XPlatVSE"].sequence_editor.strips["Sub_Builtin"]
        self.assertEqual(str(strip.text), "fallback")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestPlatformPolicies)
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestSecurityCrossPlatform))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestPosixParentWatchdog))
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestVseEncoderAndFontPolicy))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
