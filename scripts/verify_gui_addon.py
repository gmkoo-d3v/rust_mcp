#!/usr/bin/env python3
"""Verify the GUI Blender addon (`View3D > Sidebar > MCP Bridge`) and print the GUI runbook.

Safe for headless environments: static checks and the optional headless smoke run use a temporary
appdata copy unless `--install` is passed with `--appdata`.

Usage:
    python scripts/verify_gui_addon.py [--install] [--appdata <dir>] [--headless-smoke] [--blender <exe>]
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON_SRC = REPO_ROOT / "python"
if str(PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(PYTHON_SRC))
from bridge import platform_compat  # noqa: E402

ADDON_SRC = PYTHON_SRC / "blender_mcp_bridge.py"
SCENE_SRC = PYTHON_SRC / "bridge" / "scene.py"
DEFAULT_BLENDER = platform_compat.default_blender_executable()

RUNBOOK = """GUI addon verification (View3D > Sidebar > MCP Bridge):
1. Install the addon:
   - Interactive: run `python scripts/verify_gui_addon.py --install` (uses the platform Blender addon directory).
   - Or from MCP: blender_session {action: "install_addon"}.
2. Launch GUI Blender (not --background), open Preferences > Add-ons, enable
   "Rust Blender CRUD MCP Bridge". The sidebar tab "MCP Bridge" appears in the 3D View.
3. Panel check:
   - Stopped state shows "Status: Stopped" and the "Start MCP Bridge" operator.
   - Click Start: panel shows "Status: Running (host:port)" and a 10-character token
     prefix followed by "..." (never the full 64-character token).
   - Click Stop: bridge stops and panel returns to Stopped.
4. scene_manage new_scene survival:
   - With the bridge running, call scene_manage {action: "new_scene"} via MCP.
   - The addon must stay enabled and the bridge must stay alive (panel still Running).
   - Failure symptom: read_factory_settings was used and the addon/bridge died.
5. Repeat checks after opening a .blend and after restarting Blender.
Automated headless smoke: python scripts/verify_gui_addon.py --headless-smoke
"""

SMOKE_SCRIPT = r'''
import sys
import types

ADDONS_DIR = r"__ADDONS_DIR__"
if ADDONS_DIR not in sys.path:
    sys.path.insert(0, ADDONS_DIR)

import addon_utils
addon_utils.modules(refresh=True)

import blender_mcp_bridge as addon

assert addon.__package__ == "blender_mcp_bridge", f"expected package addon, got {addon.__package__!r}"
addon.register()
assert hasattr(addon, "MCP_PT_BridgePanel"), "panel class missing"
panel = addon.MCP_PT_BridgePanel
assert panel.bl_category == "MCP Bridge", panel.bl_category
assert panel.bl_space_type == "VIEW_3D", panel.bl_space_type
assert panel.bl_region_type == "UI", panel.bl_region_type


class FakeLayout:
    def __init__(self):
        self.labels = []
        self.ops = []

    def label(self, text=""):
        self.labels.append(text)

    def operator(self, idname):
        self.ops.append(idname)


class FakePanelSelf:
    def __init__(self):
        self.layout = FakeLayout()


token = "0123456789abcdef0123456789abcdef"
fake_bridge = types.SimpleNamespace(
    host="127.0.0.1", port=19876, token=token, stop_requested=False
)
holder = addon._holder()
holder.instance = fake_bridge
running = FakePanelSelf()
panel.draw(running, types.SimpleNamespace())
assert any(label == f"Status: Running (127.0.0.1:19876)" for label in running.layout.labels), running.layout.labels
assert any("0123456789..." in label for label in running.layout.labels), running.layout.labels
assert not any(token in label for label in running.layout.labels), "full token leaked"
assert any(op == "mcp.stop_bridge" for op in running.layout.ops), running.layout.ops

holder.instance = None
stopped = FakePanelSelf()
panel.draw(stopped, types.SimpleNamespace())
assert any("Stopped" in label for label in stopped.layout.labels), stopped.layout.labels
assert any(op == "mcp.start_bridge" for op in stopped.layout.ops), stopped.layout.ops

addon.unregister()
print("GUI_ADDON_SMOKE_OK")
'''


def default_appdata_base() -> Path:
    if sys.platform == "win32":
        appdata = (os.environ.get("APPDATA") or "").strip()
        return Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    if sys.platform == "darwin":
        return Path.home()
    config_home = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    return Path(config_home) if config_home else Path.home() / ".config"


def resolve_target(appdata: Path | None = None) -> Path:
    if appdata is not None:
        return platform_compat.default_addon_target(base=appdata)
    if (os.environ.get("BLENDER_USER_SCRIPTS") or "").strip():
        return platform_compat.default_addon_target()
    return platform_compat.default_addon_target(base=default_appdata_base())


def check_source() -> list[str]:
    errors = []
    addon_text = ADDON_SRC.read_text(encoding="utf-8")
    for needle in (
        'bl_category = "MCP Bridge"',
        "inst.token[:10]",
        "mcp.start_bridge",
        "mcp.stop_bridge",
        '"location": "View3D > Sidebar > MCP Bridge"',
    ):
        if needle not in addon_text:
            errors.append(f"addon source missing {needle!r}")
    scene_text = SCENE_SRC.read_text(encoding="utf-8")
    start = scene_text.find('if action == "new_scene":')
    end = scene_text.find('if action == "open_file":', start)
    if start == -1 or end == -1:
        errors.append("could not locate new_scene branch in bridge/scene.py")
    else:
        branch = scene_text[start:end]
        if "read_homefile" not in branch:
            errors.append("new_scene must call read_homefile")
        if "load_ui=False" not in branch or "use_factory_startup=True" not in branch:
            errors.append("new_scene must pass load_ui=False and use_factory_startup=True")
        if "read_factory_settings" in branch:
            errors.append("new_scene must not use read_factory_settings (kills the GUI addon)")
    transport_text = (PYTHON_SRC / "bridge" / "transport.py").read_text(encoding="utf-8")
    if "load_post.append(_on_load_post)" not in transport_text:
        errors.append("load_post handler registration missing")
    return errors


def _ignore_non_python_entries(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    dir_path = Path(directory)
    for name in names:
        p = dir_path / name
        if p.is_dir():
            if name == "__pycache__":
                ignored.add(name)
        elif p.suffix != ".py":
            ignored.add(name)
    return ignored


def install_addon(appdata: Path | None = None) -> Path:
    if not ADDON_SRC.is_file():
        raise FileNotFoundError(ADDON_SRC)
    target = resolve_target(appdata)
    addon_dir = target.parent
    addons_root = addon_dir.parent
    addon_dir.mkdir(parents=True, exist_ok=True)
    legacy_file = addons_root / "blender_mcp_bridge.py"
    if legacy_file.is_file():
        legacy_file.unlink()
    shutil.copy2(ADDON_SRC, target)
    package_src = PYTHON_SRC / "bridge"
    package_dst = addon_dir / "bridge"
    if package_dst.exists():
        shutil.rmtree(package_dst)
    shutil.copytree(package_src, package_dst, ignore=_ignore_non_python_entries)
    return target


def headless_smoke(blender: Path, appdata: Path) -> tuple[bool, str]:
    target = install_addon(appdata)
    addons_root = target.parent.parent
    smoke_path = appdata / "_gui_addon_smoke.py"
    smoke_path.write_text(
        SMOKE_SCRIPT.replace("__ADDONS_DIR__", str(addons_root).replace("\\", "\\\\")),
        encoding="utf-8",
    )
    tmp = Path(tempfile.mkdtemp(prefix="bmb_gui_smoke_"))
    env = os.environ.copy()
    env["APPDATA"] = str(appdata)
    env["HOME"] = str(appdata)
    env["XDG_CONFIG_HOME"] = str(appdata)
    env["BLENDER_USER_SCRIPTS"] = str(addons_root.parent)
    env["BLENDER_MCP_INSTANCE_FILE"] = str(tmp / "instance.json")
    env["BLENDER_MCP_ROOTS"] = str(tmp)
    env["BLENDER_ALLOW_EXEC_BPY"] = "true"
    try:
        proc = subprocess.run(
            [str(blender), "--background", "--factory-startup", "--python", str(smoke_path)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    output = proc.stdout + proc.stderr
    ok = (
        proc.returncode == 0
        and "GUI_ADDON_SMOKE_OK" in output
        and "missing 'bl_info'" not in output
    )
    return ok, output


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install", action="store_true", help="copy addon into --appdata (default APPDATA)")
    parser.add_argument("--appdata", default="", help="override APPDATA for install / smoke")
    parser.add_argument("--headless-smoke", action="store_true", help="run Blender background smoke check")
    parser.add_argument(
        "--blender",
        default=(os.environ.get("BLENDER_EXECUTABLE") or "").strip() or str(DEFAULT_BLENDER),
    )
    args = parser.parse_args()

    errors = check_source()
    if errors:
        for err in errors:
            print(f"FAIL {err}", file=sys.stderr)
        return 1
    print("PASS addon source checks (panel, masked token, new_scene read_homefile)")

    explicit_appdata = Path(args.appdata) if args.appdata else None
    if args.install:
        target = install_addon(explicit_appdata)
        print(f"installed addon to {target}")

    if args.headless_smoke:
        smoke_appdata = explicit_appdata if explicit_appdata is not None else Path(tempfile.mkdtemp(prefix="bmb_gui_appdata_"))
        cleanup = explicit_appdata is None
        try:
            ok, output = headless_smoke(Path(args.blender), smoke_appdata)
        finally:
            if cleanup:
                shutil.rmtree(smoke_appdata, ignore_errors=True)
        if not ok:
            print(output, file=sys.stderr)
            print("FAIL headless GUI addon smoke", file=sys.stderr)
            return 1
        print("PASS headless GUI addon smoke (panel draw, 10-char masked token, start/stop operators)")

    if not args.install and not args.headless_smoke:
        print(RUNBOOK)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
