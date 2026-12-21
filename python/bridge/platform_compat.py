from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath

BLENDER_VERSION_DIR = "5.2"
DEFAULT_WINDOWS_BLENDER_EXECUTABLE = "C:/Program Files/Blender Foundation/Blender 5.2/blender.exe"
DEFAULT_MACOS_BLENDER_EXECUTABLE = "/Applications/Blender.app/Contents/MacOS/Blender"

VSE_FONT_TOKENS = (
    "default",
    "sans",
    "serif",
    "mono",
    "noto",
    "apple_gothic",
    "malgun",
    "malgunbd",
    "gulim",
    "batang",
    "dotum",
)

VSE_ENCODERS = (
    "auto",
    "h264_nvenc",
    "h264_videotoolbox",
    "h264_vaapi",
    "h264_amf",
    "h264_qsv",
    "libx264",
)

VSE_HARDWARE_ENCODERS = frozenset(
    {"h264_nvenc", "h264_videotoolbox", "h264_vaapi", "h264_amf", "h264_qsv"}
)

_WINDOWS_FONT_FILES = {
    "default": ("malgun.ttf", "arial.ttf", "segoeui.ttf"),
    "sans": ("arial.ttf", "segoeui.ttf", "malgun.ttf"),
    "serif": ("times.ttf", "georgia.ttf", "batang.ttc"),
    "mono": ("consola.ttf", "cour.ttf"),
    "noto": ("NotoSansKR-Regular.ttf", "NotoSansCJK-Regular.ttc", "NotoSansCJKkr-Regular.otf"),
    "apple_gothic": ("AppleGothic.ttf",),
    "malgun": ("malgun.ttf",),
    "malgunbd": ("malgunbd.ttf",),
    "gulim": ("gulim.ttc",),
    "batang": ("batang.ttc",),
    "dotum": ("dotum.ttf",),
}

_MACOS_FONT_PATHS = {
    "default": (
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
    ),
    "sans": (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    ),
    "serif": (
        "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
        "/System/Library/Fonts/Times.ttc",
        "/System/Library/Fonts/Supplemental/Georgia.ttf",
    ),
    "mono": (
        "/System/Library/Fonts/SFNSMono.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Supplemental/Courier New.ttf",
    ),
    "noto": (
        "/System/Library/Fonts/NotoSansCJK-Regular.ttc",
        "/Library/Fonts/NotoSansCJK-Regular.ttc",
        "/System/Library/Fonts/Supplemental/NotoSansCJK-Regular.ttc",
    ),
    "apple_gothic": (
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    ),
    "malgun": (
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ),
    "malgunbd": (
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    ),
    "gulim": (
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    ),
    "batang": (
        "/System/Library/Fonts/Supplemental/AppleMyungjo.ttf",
        "/System/Library/Fonts/Times.ttc",
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    ),
    "dotum": (
        "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    ),
}

_LINUX_FONT_FILES = {
    "default": (
        "NotoSansCJK-Regular.ttc",
        "NotoSansCJKkr-Regular.otf",
        "NotoSansKR-Regular.ttf",
        "NanumGothic.ttf",
        "DejaVuSans.ttf",
        "LiberationSans-Regular.ttf",
    ),
    "sans": (
        "DejaVuSans.ttf",
        "LiberationSans-Regular.ttf",
        "NotoSansCJK-Regular.ttc",
        "NanumGothic.ttf",
    ),
    "serif": (
        "DejaVuSerif.ttf",
        "LiberationSerif-Regular.ttf",
        "NotoSerifCJK-Regular.ttc",
        "NanumMyeongjo.ttf",
    ),
    "mono": (
        "DejaVuSansMono.ttf",
        "LiberationMono-Regular.ttf",
        "NotoSansMono-Regular.ttf",
    ),
    "noto": (
        "NotoSansCJK-Regular.ttc",
        "NotoSansCJKkr-Regular.otf",
        "NotoSansKR-Regular.ttf",
        "NotoSans-Regular.ttf",
    ),
    "apple_gothic": (),
    "malgun": (
        "NotoSansCJK-Regular.ttc",
        "NotoSansCJKkr-Regular.otf",
        "NanumGothic.ttf",
        "DejaVuSans.ttf",
    ),
    "malgunbd": (
        "NotoSansCJK-Bold.ttc",
        "NanumGothicBold.ttf",
        "DejaVuSans-Bold.ttf",
        "LiberationSans-Bold.ttf",
    ),
    "gulim": ("NotoSansCJK-Regular.ttc", "NanumGothic.ttf", "DejaVuSans.ttf"),
    "batang": (
        "NotoSerifCJK-Regular.ttc",
        "NanumMyeongjo.ttf",
        "DejaVuSerif.ttf",
        "LiberationSerif-Regular.ttf",
    ),
    "dotum": ("NotoSansCJK-Regular.ttc", "NanumGothic.ttf", "DejaVuSans.ttf"),
}

_LINUX_FONT_ROOTS = ("/usr/share/fonts", "/usr/local/share/fonts")
_LINUX_FONT_SUBDIRS = (
    "opentype/noto",
    "noto-cjk",
    "truetype/noto",
    "noto",
    "truetype/nanum",
    "truetype/dejavu",
    "dejavu",
    "truetype/liberation",
    "liberation",
    "truetype",
    "TTF",
    "",
)

_FC_MATCH_FAMILIES = {
    "default": "sans-serif",
    "sans": "sans-serif",
    "serif": "serif",
    "mono": "monospace",
    "noto": "Noto Sans CJK KR",
    "malgun": "sans-serif",
    "malgunbd": "sans-serif:weight=bold",
    "gulim": "sans-serif",
    "batang": "serif",
    "dotum": "sans-serif",
}

_FC_MATCH_FONT_EXTS = (".ttf", ".ttc", ".otf")


def current_os() -> str:
    return _os_name_for(sys.platform)


def _os_name_for(platform: str) -> str:
    if platform == "win32":
        return "windows"
    if platform == "darwin":
        return "macos"
    return "linux"


_ASCII_LOWER_TABLE = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz"
)
_ASCII_UPPER_TABLE = str.maketrans(
    "abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
)


def ascii_lower(text: str) -> str:
    return str(text).translate(_ASCII_LOWER_TABLE)


def ascii_upper(text: str) -> str:
    return str(text).translate(_ASCII_UPPER_TABLE)


def _non_empty(value: str | None) -> str | None:
    if value is None:
        return None
    trimmed = str(value).strip()
    return trimmed or None


def _windows_path(*parts: str) -> Path:
    return Path(PureWindowsPath(*parts).as_posix())


def _posix_path(*parts: str) -> Path:
    return Path(PurePosixPath(*parts).as_posix())


def _path_for(os_name: str, value: str, *extra: str) -> Path:
    if os_name == "windows":
        return _windows_path(value, *extra)
    return _posix_path(value, *extra)


def _find_in_path(os_name: str, path_env: str | None, file_name: str, exists) -> Path | None:
    if not path_env:
        return None
    separator = ";" if os_name == "windows" else ":"
    for raw in path_env.split(separator):
        directory = raw.strip().strip('"')
        if not directory:
            continue
        candidate = _path_for(os_name, directory, file_name)
        if exists(candidate):
            return candidate
    return None


def _default_blender_executable_for(os_name: str, path_env: str | None, home: str | None, exists) -> Path:
    home = _non_empty(home)
    if os_name == "windows":
        default = _windows_path(DEFAULT_WINDOWS_BLENDER_EXECUTABLE)
        if exists(default):
            return default
        return _find_in_path(os_name, path_env, "blender.exe", exists) or default
    if os_name == "macos":
        default = _posix_path(DEFAULT_MACOS_BLENDER_EXECUTABLE)
        if exists(default):
            return default
        if home:
            user_app = _posix_path(home, "Applications/Blender.app/Contents/MacOS/Blender")
            if exists(user_app):
                return user_app
        return _find_in_path(os_name, path_env, "blender", exists) or default
    found = _find_in_path(os_name, path_env, "blender", exists)
    if found is not None:
        return found
    for fixed in ("/usr/bin/blender", "/usr/local/bin/blender", "/snap/bin/blender"):
        candidate = _posix_path(fixed)
        if exists(candidate):
            return candidate
    return _posix_path("blender")


def default_blender_executable() -> Path:
    return _default_blender_executable_for(
        current_os(),
        _non_empty(os.environ.get("PATH")),
        _non_empty(os.environ.get("HOME")),
        lambda p: p.exists(),
    )


def _default_instance_file_for(os_name: str, lookup, temp_dir: Path) -> Path:
    if os_name == "windows":
        base = _non_empty(lookup("LOCALAPPDATA"))
        root = _path_for(os_name, base) if base else Path(temp_dir)
    elif os_name == "macos":
        home = _non_empty(lookup("HOME"))
        root = _path_for(os_name, home, "Library", "Caches") if home else Path(temp_dir)
    else:
        state = _non_empty(lookup("XDG_STATE_HOME"))
        home = _non_empty(lookup("HOME"))
        runtime = _non_empty(lookup("XDG_RUNTIME_DIR"))
        if state:
            root = _path_for(os_name, state)
        elif home:
            root = _path_for(os_name, home, ".local", "state")
        elif runtime:
            root = _path_for(os_name, runtime)
        else:
            root = Path(temp_dir)
    return root / "rust-blender-mcp" / "instance.json"


def default_instance_file() -> Path:
    return _default_instance_file_for(current_os(), os.environ.get, Path(tempfile.gettempdir()))


def _split_roots_env_for(os_name: str, raw: str) -> list[Path]:
    if os_name == "windows":
        return [_windows_path(part.strip()) for part in raw.split(";") if part.strip()]
    return [_posix_path(part.strip()) for part in raw.split(":") if part.strip()]


def split_roots_env(raw: str) -> list[Path]:
    return _split_roots_env_for(current_os(), raw)


def _join_roots_env_for(os_name: str, roots: list[Path]) -> str:
    delimiter = ";" if os_name == "windows" else ":"
    return delimiter.join(root.as_posix() for root in roots)


def join_roots_env(roots: list[Path]) -> str:
    return _join_roots_env_for(current_os(), roots)


def _addon_layout(os_name: str, root: Path) -> Path:
    if os_name == "windows":
        blender_root = root / "Blender Foundation" / "Blender"
    elif os_name == "macos":
        blender_root = root / "Library" / "Application Support" / "Blender"
    else:
        blender_root = root / "blender"
    return (
        blender_root
        / BLENDER_VERSION_DIR
        / "scripts"
        / "addons"
        / "blender_mcp_bridge"
        / "__init__.py"
    )


def _default_addon_target_for(os_name: str, lookup, base: Path | None = None) -> Path:
    if base is not None:
        return _addon_layout(os_name, Path(base))
    user_scripts = _non_empty(lookup("BLENDER_USER_SCRIPTS"))
    if user_scripts:
        return _path_for(os_name, user_scripts, "addons", "blender_mcp_bridge", "__init__.py")
    if os_name == "windows":
        value = _non_empty(lookup("APPDATA"))
        if value is None:
            raise RuntimeError("APPDATA env var is missing")
        root = _path_for(os_name, value)
    elif os_name == "macos":
        value = _non_empty(lookup("HOME"))
        if value is None:
            raise RuntimeError("HOME env var is missing")
        root = _path_for(os_name, value)
    else:
        config_home = _non_empty(lookup("XDG_CONFIG_HOME"))
        if config_home is not None:
            root = _path_for(os_name, config_home)
        else:
            home = _non_empty(lookup("HOME"))
            if home is None:
                raise RuntimeError("HOME or XDG_CONFIG_HOME env var is missing")
            root = _path_for(os_name, home, ".config")
    return _addon_layout(os_name, root)


def default_addon_target(base: Path | None = None) -> Path:
    return _default_addon_target_for(current_os(), os.environ.get, base)


def _is_version_component(component: str) -> bool:
    parts = component.split(".")
    return (
        len(parts) == 2
        and all(part and part.isascii() and part.isdigit() for part in parts)
    )


def is_blender_config_dir(lower_parts: tuple[str, ...]) -> bool:
    parts = tuple(lower_parts)
    for index, part in enumerate(parts):
        if part == "blender foundation" and "config" in parts[index + 1 :]:
            return True
        if part in ("application support", ".config"):
            for candidate in range(index + 1, len(parts)):
                if parts[candidate] == "blender":
                    if "config" in parts[candidate + 1 :]:
                        return True
                    break
    for index in range(len(parts) - 2):
        if (
            parts[index] == "blender"
            and _is_version_component(parts[index + 1])
            and parts[index + 2] == "config"
        ):
            return True
    return False


def _cycles_gpu_backends_for(os_name: str) -> tuple[str, ...]:
    if os_name == "macos":
        return ("METAL",)
    return ("OPTIX", "CUDA", "HIP", "ONEAPI")


def cycles_gpu_backends() -> tuple[str, ...]:
    return _cycles_gpu_backends_for(current_os())


def _vse_encoder_probe_order_for(os_name: str) -> tuple[str, ...]:
    if os_name == "macos":
        return ("h264_videotoolbox", "libx264")
    if os_name == "windows":
        return ("h264_nvenc", "h264_amf", "h264_qsv", "libx264")
    return ("h264_nvenc", "h264_vaapi", "h264_qsv", "libx264")


def vse_encoder_probe_order() -> tuple[str, ...]:
    return _vse_encoder_probe_order_for(current_os())


def _vse_system_font_candidates_for(os_name: str, token: str, home: str | None = None) -> list[Path]:
    token = ascii_lower(_non_empty(token) or "default")
    home = _non_empty(home)
    if os_name == "windows":
        fonts = PureWindowsPath("C:/Windows/Fonts")
        return [
            Path((fonts / name).as_posix()) for name in _WINDOWS_FONT_FILES.get(token, ())
        ]
    if os_name == "macos":
        out = [Path(PurePosixPath(path).as_posix()) for path in _MACOS_FONT_PATHS.get(token, ())]
        if home:
            user_dir = PurePosixPath(home) / "Library" / "Fonts"
            for path in _MACOS_FONT_PATHS.get(token, ()):
                out.append(Path((user_dir / PurePosixPath(path).name).as_posix()))
        return out
    out: list[Path] = []
    roots = [PurePosixPath(root) for root in _LINUX_FONT_ROOTS]
    if home:
        roots.extend(
            [
                PurePosixPath(home) / ".local" / "share" / "fonts",
                PurePosixPath(home) / ".fonts",
            ]
        )
    for filename in _LINUX_FONT_FILES.get(token, ()):
        for root in roots:
            for subdir in _LINUX_FONT_SUBDIRS:
                candidate = root / subdir / filename if subdir else root / filename
                out.append(Path(candidate.as_posix()))
    return out


def vse_system_font_candidates(token: str) -> list[Path]:
    return _vse_system_font_candidates_for(current_os(), token, os.environ.get("HOME"))


def fc_match_font(token: str) -> Path | None:
    if current_os() != "linux":
        return None
    fc_match = shutil.which("fc-match")
    if not fc_match:
        return None
    family = _FC_MATCH_FAMILIES.get(ascii_lower(_non_empty(token) or "default"))
    if family is None:
        return None
    try:
        proc = subprocess.run(
            [fc_match, "-f", "%{file}", family],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        return None
    candidate = Path(lines[0])
    if candidate.is_file() and ascii_lower(candidate.suffix) in _FC_MATCH_FONT_EXTS:
        return candidate
    return None


def resolve_vse_font_path(token: str) -> Path | None:
    for candidate in vse_system_font_candidates(token):
        if candidate.is_file():
            return candidate
    return fc_match_font(token)


def _mcp_binary_candidates_for(
    os_name: str, repo_root: Path, prefer_release: bool = False
) -> list[Path]:
    target = Path(repo_root) / "target"
    if os_name != "windows":
        bases = (
            (target / "release", target / "debug")
            if prefer_release
            else (target / "debug", target / "release")
        )
        return [base / "blender-mcp" for base in bases]
    legacy = target / "x86_64-pc-windows-gnu"
    names = ("blender-mcp.exe", "blender-mcp")
    primary = (
        (target / "release", target / "debug")
        if prefer_release
        else (target / "debug", target / "release")
    )
    legacy_bases = (
        (legacy / "release", legacy / "debug")
        if prefer_release
        else (legacy / "debug", legacy / "release")
    )
    return [
        base / name for base in (*primary, *legacy_bases) for name in names
    ]


def default_mcp_binary(repo_root: Path | None = None, prefer_release: bool = False) -> Path:
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    candidates = _mcp_binary_candidates_for(current_os(), root, prefer_release)
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]
