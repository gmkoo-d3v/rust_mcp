#!/usr/bin/env python3
"""Enforce recurring blender-mcp architectural and hygiene invariants.

Every check encodes a concrete bug class discovered in past audit waves and names
the exact fix in its failure diagnostic.

Usage:
    python scripts/check_repo_invariants.py [--repo <dir>]
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _iter_python_files(root: Path, rel_paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for rel in rel_paths:
        p = root / rel
        if p.is_file() and p.suffix == ".py":
            out.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob("*.py")):
                if "__pycache__" not in child.parts:
                    out.append(child)
    return out


def check_addon_single_package_layout(repo: Path) -> list[str]:
    errors: list[str] = []
    session_rs = (repo / "src" / "session.rs").read_text(encoding="utf-8")
    platform_rs = (repo / "src" / "platform.rs").read_text(encoding="utf-8")
    platform_py = (repo / "python" / "bridge" / "platform_compat.py").read_text(encoding="utf-8")
    if "resolve_addon_target_for" not in session_rs or "default_addon_target_for" not in session_rs:
        errors.append(
            "[addon-package-layout] src/session.rs must resolve addon targets through "
            "platform::resolve_addon_target_for and platform::default_addon_target_for."
        )
    for token in (
        '.join("blender_mcp_bridge")',
        '.join("__init__.py")',
        '"Blender Foundation"',
        '"Application Support"',
        '"scripts"',
        '"addons"',
    ):
        if token not in platform_rs:
            errors.append(
                f"[addon-package-layout] src/platform.rs is missing {token!r}; keep the "
                "Windows, macOS, and Linux addon layouts in scripts/addons/blender_mcp_bridge/__init__.py."
            )
    for token in (
        '"blender_mcp_bridge"',
        '"__init__.py"',
        '"Blender Foundation"',
        '"Application Support"',
        '"scripts"',
        '"addons"',
        '"BLENDER_USER_SCRIPTS"',
    ):
        if token not in platform_py:
            errors.append(
                f"[addon-package-layout] python/bridge/platform_compat.py is missing {token!r}; "
                "keep Python addon targets in 1:1 parity with src/platform.rs."
            )
    verify_py = (repo / "scripts" / "verify_gui_addon.py").read_text(encoding="utf-8")
    if "default_addon_target" not in verify_py:
        errors.append(
            "[addon-package-layout] scripts/verify_gui_addon.py must resolve the addon target "
            "through platform_compat.default_addon_target for Windows, macOS, and Linux."
        )
    if "copytree(" not in verify_py:
        errors.append(
            "[addon-recursive-copy] scripts/verify_gui_addon.py install_addon must use recursive "
            "shutil.copytree so nested python/bridge subpackages are never dropped."
        )
    return errors


def check_no_read_factory_settings_in_bridge(repo: Path) -> list[str]:
    errors: list[str] = []
    for path in _iter_python_files(repo, ["python/bridge", "python/blender_mcp_bridge.py"]):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            if "read_factory_settings" in line:
                rel = path.relative_to(repo)
                errors.append(
                    f"[no-read-factory-settings] {rel}:{lineno} calls read_factory_settings; "
                    "replace with bpy.ops.wm.read_homefile(use_empty=..., load_ui=False, "
                    "use_factory_startup=True) so the GUI addon and View3D sidebar survive."
                )
    return errors


def check_no_bare_except(repo: Path) -> list[str]:
    errors: list[str] = []
    files = _iter_python_files(repo, ["python/bridge", "python/blender_mcp_bridge.py", "scripts"])
    for path in files:
        text = path.read_text(encoding="utf-8")
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError as exc:
            errors.append(f"[syntax] {path.relative_to(repo)}:{exc.lineno}: {exc.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and node.type is None:
                rel = path.relative_to(repo)
                errors.append(
                    f"[no-bare-except] {rel}:{node.lineno} uses bare 'except:'; "
                    "catch a specific exception type or 'except Exception:' instead."
                )
    return errors


def check_no_hardcoded_user_paths(repo: Path) -> list[str]:
    errors: list[str] = []
    pattern = re.compile(
        r"(?:[A-Za-z]:[/\\]Users[/\\][^/\\:\"'\s]+|/(?:Users|home)/[^/\\:\"'\s]+)",
        re.IGNORECASE,
    )
    allow_examples = frozenset({"alice", "bob", "yourname", "<user>"})
    targets: list[Path] = []
    for rel in ("src", "python/bridge", "python/blender_mcp_bridge.py", "scripts"):
        p = repo / rel
        if p.is_file():
            targets.append(p)
        elif p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix in (".rs", ".py") and "__pycache__" not in child.parts:
                    targets.append(child)
    for path in targets:
        if path.name == "check_repo_invariants.py":
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in pattern.finditer(line):
                hit = m.group(0)
                user_tail = re.split(r"[/\\]", hit)[-1].lower()
                if user_tail in allow_examples:
                    continue
                rel = path.relative_to(repo)
                errors.append(
                    f"[no-hardcoded-user-path] {rel}:{lineno} contains hardcoded user path {hit!r}; "
                    "derive paths dynamically via Path.home(), Path(__file__), os.environ, or tempfile."
                )
    return errors


def check_no_unclosed_popen_open_handles(repo: Path) -> list[str]:
    errors: list[str] = []
    for path in _iter_python_files(repo, ["scripts"]):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_popen = (isinstance(func, ast.Attribute) and func.attr == "Popen") or (
                isinstance(func, ast.Name) and func.id == "Popen"
            )
            if not is_popen:
                continue
            for kw in node.keywords:
                if kw.arg in ("stdin", "stdout", "stderr") and isinstance(kw.value, ast.Call):
                    inner = kw.value.func
                    if isinstance(inner, ast.Name) and inner.id == "open":
                        rel = path.relative_to(repo)
                        errors.append(
                            f"[no-unclosed-popen-handle] {rel}:{node.lineno} passes inline open() to "
                            f"Popen({kw.arg}=...); open with a context manager or close in finally."
                        )
    return errors


def check_rust_python_sandbox_parity(repo: Path) -> list[str]:
    errors: list[str] = []
    cfg_rs = (repo / "src" / "config.rs").read_text(encoding="utf-8")
    platform_rs = (repo / "src" / "platform.rs").read_text(encoding="utf-8")
    sec_py = (repo / "python" / "bridge" / "security.py").read_text(encoding="utf-8")
    platform_py = (repo / "python" / "bridge" / "platform_compat.py").read_text(encoding="utf-8")
    for token in ("is_windows_reserved_device_name", "CONIN$", "is_reparse_or_symlink", "is_loopback_host"):
        if token not in cfg_rs:
            errors.append(
                f"[sandbox-parity] src/config.rs is missing required sandbox guard {token!r}; "
                "restore it and re-run formal_sandbox_and_png_bounds."
            )
    if "pub fn is_blender_config_dir" not in platform_rs or "is_blender_config_dir" not in cfg_rs:
        errors.append(
            "[sandbox-parity] src/platform.rs must define is_blender_config_dir and src/config.rs "
            "must call it so Windows, macOS, and Linux Blender config directories stay blocked."
        )
    for token in ("_is_windows_reserved_device_name", "CONIN$", "_trim_trailing_dot_space"):
        if token not in sec_py:
            errors.append(
                f"[sandbox-parity] python/bridge/security.py is missing required sandbox guard {token!r}; "
                "keep Python path validation in parity with src/config.rs."
            )
    if "def is_blender_config_dir" not in platform_py or "is_blender_config_dir" not in sec_py:
        errors.append(
            "[sandbox-parity] python/bridge/platform_compat.py must define is_blender_config_dir and "
            "python/bridge/security.py must call it in parity with src/config.rs."
        )
    return errors


def check_no_phantom_scene_read_action(repo: Path) -> list[str]:
    errors: list[str] = []
    pat = re.compile(r'["\']scene_read["\']\s*,\s*\{[^}]*["\']action["\']')
    for path in _iter_python_files(repo, ["scripts", "python/tests"]):
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if pat.search(line):
                rel = path.relative_to(repo)
                errors.append(
                    f"[no-phantom-scene-read-action] {rel}:{lineno} passes an 'action' key to scene_read; "
                    "scene_read takes no action parameter, pass {} or include_* booleans only."
                )
    return errors


def check_mutation_anchors_exist(repo: Path) -> list[str]:
    errors: list[str] = []
    mut_path = repo / "scripts" / "mutation_test.py"
    if not mut_path.is_file():
        return ["[mutation-anchors] scripts/mutation_test.py not found"]
    spec = importlib.util.spec_from_file_location("_mcp_mutation_check", mut_path)
    if spec is None or spec.loader is None:
        return ["[mutation-anchors] failed to load scripts/mutation_test.py"]
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mutants = getattr(mod, "MUTANTS", [])
    if not mutants:
        return ["[mutation-anchors] MUTANTS list is empty in scripts/mutation_test.py"]
    for m in mutants:
        target = repo / m["file"]
        if not target.is_file():
            errors.append(
                f"[mutation-anchors] mutant {m['id']!r} references missing file {m['file']!r}; "
                "update scripts/mutation_test.py to point at the moved file."
            )
            continue
        text = target.read_text(encoding="utf-8")
        expected_count = int(m.get("count", 1))
        found = text.count(m["find"])
        if found < expected_count:
            errors.append(
                f"[mutation-anchors] mutant {m['id']!r} anchor in {m['file']!r} matched {found} time(s) "
                f"(expected >= {expected_count}); update its 'find'/'replace' in scripts/mutation_test.py."
            )
    return errors


def run_all_checks(repo: Path) -> list[str]:
    checks = [
        check_addon_single_package_layout,
        check_no_read_factory_settings_in_bridge,
        check_no_bare_except,
        check_no_hardcoded_user_paths,
        check_no_unclosed_popen_open_handles,
        check_rust_python_sandbox_parity,
        check_no_phantom_scene_read_action,
        check_mutation_anchors_exist,
    ]
    errors: list[str] = []
    for fn in checks:
        errors.extend(fn(repo))
    return errors


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=str(REPO_ROOT))
    args = parser.parse_args()
    repo = Path(args.repo).resolve()
    errors = run_all_checks(repo)
    if errors:
        for err in errors:
            print(f"FAIL {err}", file=sys.stderr)
        print(f"FAILED: {len(errors)} repo invariant violation(s).", file=sys.stderr)
        return 1
    print("PASS all 8 repo invariant checks (0 violations).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
