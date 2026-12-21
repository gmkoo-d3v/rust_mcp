bl_info = {
    "name": "Rust Blender CRUD MCP Bridge",
    "author": "Antigravity MCP",
    "version": (2, 7, 0),
    "blender": (5, 2, 0),
    "location": "View3D > Sidebar > MCP Bridge",
    "description": "Hardened local TCP bridge for the Rust Blender CRUD MCP server",
    "category": "System",
}

import argparse
import importlib
import os
import sys
import bpy

_SINGLETON_MOD_KEY = "_rust_blender_mcp_bridge_singleton"


def _path_is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)
    except ValueError:
        return False


def _module_dir(module) -> str | None:
    file_path = getattr(module, "__file__", None)
    if not file_path:
        return None
    return os.path.realpath(os.path.dirname(os.path.abspath(file_path)))


def _has_stale_bridge(root: str) -> bool:
    bridge_mod = sys.modules.get("bridge")
    if bridge_mod is not None:
        mod_dir = _module_dir(bridge_mod)
        if mod_dir is not None and not _path_is_within(mod_dir, root):
            return True
    holder = sys.modules.get(_SINGLETON_MOD_KEY)
    inst = getattr(holder, "instance", None) if holder is not None else None
    if inst is None:
        return False
    src_dir = getattr(inst, "_bridge_source_dir", None)
    if src_dir and not _path_is_within(src_dir, root):
        return True
    cls_mod = sys.modules.get(getattr(type(inst), "__module__", ""))
    cls_dir = _module_dir(cls_mod) if cls_mod is not None else None
    if cls_dir is not None and not _path_is_within(cls_dir, root):
        return True
    if bridge_mod is None and cls_dir is None and not src_dir:
        return True
    return False


def _stop_stale_singleton(inst) -> None:
    if inst is None:
        return
    for method_name in ("stop", "shutdown"):
        method = getattr(inst, method_name, None)
        if callable(method):
            try:
                method()
            except Exception:
                pass


def _prepare_direct_bridge_import(this_dir: str) -> str:
    root = os.path.realpath(os.path.abspath(this_dir))
    if _has_stale_bridge(root):
        holder = sys.modules.get(_SINGLETON_MOD_KEY)
        inst = getattr(holder, "instance", None) if holder is not None else None
        _stop_stale_singleton(inst)
        if holder is not None:
            try:
                holder.instance = None
            except Exception:
                pass
            sys.modules.pop(_SINGLETON_MOD_KEY, None)
        for name in [n for n in list(sys.modules) if n == "bridge" or n.startswith("bridge.")]:
            sys.modules.pop(name, None)
    sys.path[:] = [
        p for p in sys.path
        if not (p and os.path.realpath(os.path.abspath(p)) == root)
    ]
    sys.path.insert(0, root)
    importlib.import_module("bridge")
    return root


if __package__:
    _bridge_pkg_prefix = f"{__package__}.bridge"
else:
    _THIS_DIR = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    if __name__ == "__main__":
        _prepare_direct_bridge_import(_THIS_DIR)
    else:
        if _THIS_DIR not in sys.path:
            sys.path.insert(0, _THIS_DIR)
    _bridge_pkg_prefix = "bridge"

for _module_name in (
    "errors",
    "platform_compat",
    "security",
    "common",
    "scene",
    "materials",
    "objects",
    "rig",
    "camera",
    "render",
    "vse",
    "transport",
):
    _module = importlib.import_module(f"{_bridge_pkg_prefix}.{_module_name}")
    globals().update({k: v for k, v in vars(_module).items() if not k.startswith("__")})


class MCP_OT_StartBridge(bpy.types.Operator):
    bl_idname = "mcp.start_bridge"
    bl_label = "Start MCP Bridge"

    def execute(self, context):
        port = int(os.environ.get("BLENDER_PORT", "19876"))
        host = os.environ.get("BLENDER_HOST", "127.0.0.1")
        try:
            start_bridge(host=host, port=port, background_loop=False)
        except OSError as exc:
            self.report({"ERROR"}, f"Failed to start MCP bridge on {host}:{port}: {exc}")
            return {"CANCELLED"}
        return {"FINISHED"}

class MCP_OT_StopBridge(bpy.types.Operator):
    bl_idname = "mcp.stop_bridge"
    bl_label = "Stop MCP Bridge"

    def execute(self, context):
        shutdown_singleton()
        return {"FINISHED"}

class MCP_PT_BridgePanel(bpy.types.Panel):
    bl_label = "Rust MCP Bridge"
    bl_idname = "MCP_PT_BridgePanel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "MCP Bridge"

    def draw(self, context):
        layout = self.layout
        inst = get_singleton()
        if inst is not None and not inst.stop_requested:
            layout.label(text=f"Status: Running ({inst.host}:{inst.port})")
            layout.label(text=f"Token: {inst.token[:10]}...")
            layout.operator("mcp.stop_bridge")
        else:
            layout.label(text="Status: Stopped")
            layout.operator("mcp.start_bridge")

_CLASSES = (MCP_OT_StartBridge, MCP_OT_StopBridge, MCP_PT_BridgePanel)

def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    if not bpy.app.background:
        host = os.environ.get("BLENDER_HOST", "127.0.0.1")
        port = int(os.environ.get("BLENDER_PORT", "19876"))
        try:
            start_bridge(host=host, port=port, background_loop=False)
        except OSError as exc:
            print(f"[blender_mcp_bridge] Could not bind {host}:{port} during register: {exc}")

def unregister():
    shutdown_singleton()
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)

def _parse_cli_args():
    argv = sys.argv
    if "--" in argv:
        argv = argv[argv.index("--") + 1 :]
    else:
        argv = []
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--host", default=os.environ.get("BLENDER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("BLENDER_PORT", "19876")))
    parser.add_argument("--parent-pid", type=int, default=None)
    return parser.parse_known_args(argv)[0]

if __name__ == "__main__":
    args = _parse_cli_args()
    start_bridge(
        host=args.host,
        port=args.port,
        parent_pid=args.parent_pid,
        background_loop=bpy.app.background,
    )
