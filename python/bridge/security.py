import json
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path

from . import platform_compat
from .errors import BridgeError


def default_instance_file() -> Path:
    override = (os.environ.get("BLENDER_MCP_INSTANCE_FILE") or "").strip()
    if override:
        return Path(override)
    return platform_compat.default_instance_file()

def write_instance_json_atomic(port: int, token: str, pid: int, path: Path | None = None) -> Path:
    target = path or default_instance_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "port": int(port),
        "token": token,
        "pid": int(pid),
        "started": int(time.time()),
    }
    fd, tmp_name = tempfile.mkstemp(prefix="inst_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target

def configured_roots() -> list[Path]:
    raw = os.environ.get("BLENDER_MCP_ROOTS", "").strip()
    if raw:
        return platform_compat.split_roots_env(raw)
    return [Path.cwd(), Path(tempfile.gettempdir()) / "blender_mcp_renders"]

_WINDOWS_RESERVED_DEVICES = frozenset({
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
    "COM¹", "COM²", "COM³",
    "LPT¹", "LPT²", "LPT³",
})


def _trim_trailing_dot_space(text: str) -> str:
    return text.rstrip(". ")


def _is_windows_reserved_device_name(component: str) -> bool:
    trimmed = _trim_trailing_dot_space(component)
    stem = platform_compat.ascii_upper(trimmed.split(".", 1)[0])
    return stem in _WINDOWS_RESERVED_DEVICES


def _lower_parts(path: Path) -> tuple[str, ...]:
    return tuple(
        platform_compat.ascii_lower(_trim_trailing_dot_space(str(p).replace("\\", "/")))
        for p in path.parts
    )


def _root_prefix_parts(path: Path) -> tuple[str, ...]:
    if sys.platform == "win32":
        return _lower_parts(path)
    return tuple(str(p) for p in path.parts)


_MAX_LINK_DEPTH = 16


def _strip_verbatim_prefix(path: str) -> str:
    if sys.platform != "win32":
        return path
    if path.startswith("\\\\?\\UNC\\") or path.startswith("//?/UNC/"):
        return "\\\\" + path[8:]
    for prefix in ("\\\\?\\", "//?/"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        if os.path.islink(str(path)):
            return True
        if sys.platform == "win32":
            isjunction = getattr(os.path, "isjunction", None)
            if isjunction is not None and isjunction(str(path)):
                return True
            try:
                meta = os.lstat(str(path))
            except OSError:
                meta = None
            attrs = getattr(meta, "st_file_attributes", 0)
            if isinstance(attrs, int) and attrs & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400
            ):
                return True
    except OSError:
        return False
    return False


def _normalize_lexical(path: Path) -> Path:
    text = str(path)
    if not text:
        return path
    return Path(os.path.normpath(text))


def _resolve_safe_path(path: Path, depth: int = 0) -> Path:
    if depth > _MAX_LINK_DEPTH:
        raise BridgeError(
            "INVALID_PARAMS", f"Symlink/junction depth exceeded limit for {path}"
        )
    if os.path.exists(str(path)):
        return Path(_strip_verbatim_prefix(os.path.realpath(str(path))))
    cur = path
    tail: list[str] = []
    while not os.path.exists(str(cur)):
        if _is_reparse_or_symlink(cur):
            try:
                raw_target = os.readlink(str(cur))
            except OSError as exc:
                raise BridgeError(
                    "UNAUTHORIZED",
                    f"Refusing unreadable reparse point/symlink '{cur}': {exc}",
                )
            target = Path(_strip_verbatim_prefix(raw_target))
            if target.is_absolute():
                redirected = target
            else:
                parent = cur.parent
                if str(parent) in ("", "."):
                    redirected = target
                else:
                    resolved_parent = _resolve_safe_path(parent, depth + 1)
                    redirected = resolved_parent / target
            for seg in reversed(tail):
                redirected = redirected / seg
            redirected = _normalize_lexical(redirected)
            return _resolve_safe_path(redirected, depth + 1)
        name = cur.name
        if not name or name in (".", ".."):
            break
        tail.append(name)
        parent = cur.parent
        if str(parent) and str(parent) != str(cur):
            cur = parent
        else:
            break
    if os.path.exists(str(cur)):
        base = Path(_strip_verbatim_prefix(os.path.realpath(str(cur))))
    elif cur.name and cur.name not in (".", ".."):
        base = Path("")
    else:
        base = cur
    for seg in reversed(tail):
        base = base / seg
    return _normalize_lexical(base)


def validate_safe_path(raw_path: str, allow_addon: bool = False) -> Path:
    if not raw_path or not isinstance(raw_path, str):
        raise BridgeError("INVALID_PARAMS", "Path must be a non-empty string")
    if any(ord(ch) < 32 or 0x7F <= ord(ch) <= 0x9F for ch in raw_path):
        raise BridgeError("INVALID_PARAMS", "Path must not contain control characters")
    colon_scan = raw_path
    for pfx in ("\\\\?\\", "\\\\.\\", "//?/", "//./"):
        if colon_scan.startswith(pfx):
            colon_scan = colon_scan[len(pfx):]
            break
    if len(colon_scan) >= 2 and colon_scan[0].isascii() and colon_scan[0].isalpha() and colon_scan[1] == ":":
        colon_scan = colon_scan[2:]
    if ":" in colon_scan:
        raise BridgeError("INVALID_PARAMS", f"Path must not contain ':' outside a drive prefix: {raw_path}")
    p = Path(raw_path)
    if ".." in p.parts:
        raise BridgeError("INVALID_PARAMS", f"Path traversal '..' is forbidden: {raw_path}")
    check_parts = p.parts
    if p.anchor and check_parts and check_parts[0] == p.anchor:
        check_parts = check_parts[1:]
    for part in check_parts:
        if part in (".", ".."):
            continue
        if part.endswith(".") or part.endswith(" "):
            raise BridgeError("INVALID_PARAMS", f"Path components must not end with '.' or space: {raw_path}")
        if _is_windows_reserved_device_name(part):
            raise BridgeError("INVALID_PARAMS", f"Path must not contain Windows reserved device name '{part}': {raw_path}")
    roots = configured_roots()
    if not p.is_absolute() and not p.drive:
        base = roots[0] if roots else Path.cwd()
        p = base / p
    resolved = Path(os.path.abspath(str(_resolve_safe_path(p))))
    resolved_check_parts = resolved.parts[1:] if (resolved.anchor and resolved.parts and resolved.parts[0] == resolved.anchor) else resolved.parts
    for part in resolved_check_parts:
        if _is_windows_reserved_device_name(part):
            raise BridgeError("INVALID_PARAMS", f"Resolved path must not contain Windows reserved device name '{part}': {raw_path}")
        if sys.platform == "win32" and (part.endswith(".") or part.endswith(" ")):
            raise BridgeError("INVALID_PARAMS", f"Resolved path components must not end with '.' or space: {raw_path}")
    if not allow_addon:
        trimmed_name = _trim_trailing_dot_space(resolved.name)
        ext = platform_compat.ascii_lower(Path(trimmed_name).suffix)
        if ext in (".py", ".pyc", ".pyo", ".pyw", ".pth"):
            raise BridgeError("INVALID_PARAMS", f"Python script paths are forbidden: {raw_path}")
        parts = _lower_parts(resolved)
        for i in range(len(parts) - 1):
            if parts[i] == "scripts" and parts[i + 1] in ("addons", "startup"):
                raise BridgeError("UNAUTHORIZED", f"Restricted Blender scripts/{parts[i + 1]} path")

    target_parts = _root_prefix_parts(resolved)
    allowed = False
    for r in roots:
        r_abs = Path(
            _strip_verbatim_prefix(os.path.abspath(os.path.realpath(str(r))))
        )
        r_parts = _root_prefix_parts(r_abs)
        if r_parts and len(target_parts) >= len(r_parts) and target_parts[: len(r_parts)] == r_parts:
            allowed = True
            break
    if not allowed:
        raise BridgeError("UNAUTHORIZED", f"Path '{resolved}' is outside BLENDER_MCP_ROOTS")
    return resolved

def sanitize_name(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", str(raw)).rstrip(". ")
    if not cleaned or cleaned in (".", ".."):
        return "Object"
    if _is_windows_reserved_device_name(cleaned):
        return f"_{cleaned}"
    return cleaned


def validate_safe_blend_path(raw_path: str, for_write: bool = False) -> Path:
    resolved = validate_safe_path(raw_path)
    trimmed_name = _trim_trailing_dot_space(resolved.name)
    if platform_compat.ascii_lower(Path(resolved.name).suffix) != ".blend":
        raise BridgeError("INVALID_PARAMS", f"Only '.blend' files are allowed: {raw_path}")
    if platform_compat.ascii_lower(trimmed_name) in ("startup.blend", "userpref.blend"):
        raise BridgeError("UNAUTHORIZED", f"Blender startup/preferences file is forbidden: {resolved.name}")
    parts = _lower_parts(resolved)
    if platform_compat.is_blender_config_dir(parts):
        raise BridgeError("UNAUTHORIZED", "Blender configuration directory is forbidden")
    return resolved
