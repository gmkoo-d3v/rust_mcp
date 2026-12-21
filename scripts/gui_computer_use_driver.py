#!/usr/bin/env python3
"""Visual-Anchor Dual-Oracle GUI Computer-Use verification driver for Blender MCP Bridge.

Tailored for OpenGL/Vulkan desktop apps (like Blender 5.2) that expose no UI Automation
controls for viewport panels or preferences checkboxes:

  1. Hermetic GUI Fixture: isolated APPDATA / BLENDER_USER_CONFIG / BLENDER_USER_SCRIPTS,
     ephemeral port, PID-scoped teardown, zero mutation of user's real Blender profile.
  2. Dual-Orientation Visual-Anchor Locator: 2x-upscaled Windows WinRT OCR on both
     horizontal (0 deg) and rotated vertical (270 deg CCW) passes with word-span matching
     and screenshot-scale coordinate conversion (zero hardcoded UI coordinates).
  3. Dual-Oracle Assertions: every GUI transition asserts both Visual Oracle (OCR state,
     10-char masked token, anti-64-char token leak, panel ROI pixel MAE redraw) and
     Protocol/Runtime Oracle (instance.json, real blender-mcp.exe JSON-RPC, TCP checks).
  4. Built-in Negative Controls (--self-test): proves assertions fail on seeded bad states
     and leaked tokens before trusting green runs.
  5. Foreground Consent Safety Guard: refuses to pass --restore-window unless
     --allow-foreground is explicitly supplied after user agreement.

Usage:
    python scripts/gui_computer_use_driver.py --doctor
    python scripts/gui_computer_use_driver.py --self-test [--image <png>]
    python scripts/gui_computer_use_driver.py --execute-gui --allow-foreground [--out-dir <dir>]
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
PYTHON_DIR = REPO_ROOT / "python"
for _p in (str(SCRIPTS_DIR), str(PYTHON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from bridge import platform_compat  # noqa: E402
import verify_gui_addon  # noqa: E402

def _resolve_default_orca() -> Path:
    found = shutil.which("orca")
    if found:
        return Path(found)
    local_app = os.environ.get("LOCALAPPDATA")
    base = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
    return base / "Programs" / "orca" / "resources" / "bin" / "orca.exe"


DEFAULT_BLENDER = platform_compat.default_blender_executable()
DEFAULT_ORCA = _resolve_default_orca()
DEFAULT_MCP_BIN = platform_compat.default_mcp_binary(REPO_ROOT)
WINDOW_GEOMETRY = (80, 80, 1200, 760)


class ForegroundPermissionError(RuntimeError):
    """Raised when a foreground computer-use action is attempted without explicit consent."""


@dataclass(frozen=True)
class OcrWord:
    text: str
    x: float
    y: float
    w: float
    h: float

    @property
    def x1(self) -> float:
        return self.x + self.w

    @property
    def y1(self) -> float:
        return self.y + self.h

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0


@dataclass(frozen=True)
class OcrLine:
    text: str
    orientation: str
    words: tuple[OcrWord, ...]

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        if not self.words:
            return (0.0, 0.0, 0.0, 0.0)
        x0 = min(w.x for w in self.words)
        y0 = min(w.y for w in self.words)
        x1 = max(w.x1 for w in self.words)
        y1 = max(w.y1 for w in self.words)
        return (x0, y0, x1 - x0, y1 - y0)


@dataclass(frozen=True)
class OcrSnapshot:
    width: int
    height: int
    horizontal: tuple[OcrLine, ...]
    vertical: tuple[OcrLine, ...]

    def all_lines(self, orientation: str | None = None) -> tuple[OcrLine, ...]:
        if orientation == "horizontal":
            return self.horizontal
        if orientation == "vertical":
            return self.vertical
        return self.horizontal + self.vertical

    def full_text(self, orientation: str | None = None) -> str:
        return "\n".join(line.text for line in self.all_lines(orientation))


@dataclass(frozen=True)
class TextMatch:
    phrase: str
    matched_text: str
    orientation: str
    x: float
    y: float
    w: float
    h: float
    score: float

    @property
    def cx(self) -> float:
        return self.x + self.w / 2.0

    @property
    def cy(self) -> float:
        return self.y + self.h / 2.0


@dataclass
class OracleCheckResult:
    passed: bool
    expected_state: str
    reasons: list[str] = field(default_factory=list)
    matched: dict[str, Any] = field(default_factory=dict)


def iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def map_rot270_box_to_orig(
    bx: float,
    by: float,
    bw: float,
    bh: float,
    orig_width: float,
    scale: float = 2.0,
) -> tuple[float, float, float, float]:
    """Invert a bounding box from a Rotate270FlipNone (90 deg CCW) upscaled image to original pixels."""
    if scale <= 0:
        raise ValueError("scale must be positive")
    rx0 = bx / scale
    ry0 = by / scale
    rx1 = (bx + bw) / scale
    ry1 = (by + bh) / scale
    ox0 = max(0.0, orig_width - ry1)
    ox1 = max(ox0, orig_width - ry0)
    oy0 = max(0.0, rx0)
    oy1 = max(oy0, rx1)
    return (round(ox0, 2), round(oy0, 2), round(ox1 - ox0, 2), round(oy1 - oy0, 2))


def screenshot_px_to_window_pt(px: float, py: float, scale: float) -> tuple[int, int]:
    """Convert screenshot pixel coordinates into window-local action coordinates."""
    if scale <= 0:
        raise ValueError("scale must be positive")
    return (int(round(px / scale)), int(round(py / scale)))


def _norm_token(token: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "", token.lower())
    return cleaned


def _norm_loose(token: str) -> str:
    # Normalize common small-font OCR confusions on dark themes (l/I/1, O/0).
    cleaned = _norm_token(token)
    return cleaned.replace("1", "l").replace("0", "o")


def _tokens_match(observed: str, target: str, fuzzy: bool = True) -> float:
    obs = _norm_token(observed)
    tgt = _norm_token(target)
    if not obs or not tgt:
        return 0.0
    if obs == tgt:
        return 1.0
    if not fuzzy:
        return 0.0
    obs_l = _norm_loose(observed)
    tgt_l = _norm_loose(target)
    if obs_l == tgt_l:
        return 0.92
    if len(tgt) >= 3 and (tgt in obs or tgt_l in obs_l):
        return 0.85
    if len(obs) >= 4 and len(tgt) >= 4 and abs(len(obs) - len(tgt)) <= 1:
        # Allow single-character edit distance for 4+ char UI words (e.g. 'Adclons' vs 'Addons').
        i = j = edits = 0
        while i < len(obs_l) and j < len(tgt_l):
            if obs_l[i] == tgt_l[j]:
                i += 1
                j += 1
            else:
                edits += 1
                if edits > 1:
                    break
                if len(obs_l) > len(tgt_l):
                    i += 1
                elif len(tgt_l) > len(obs_l):
                    j += 1
                else:
                    i += 1
                    j += 1
        edits += (len(obs_l) - i) + (len(tgt_l) - j)
        if edits <= 1:
            return 0.78
    return 0.0


def _in_roi(cx: float, cy: float, roi: tuple[float, float, float, float] | None) -> bool:
    if roi is None:
        return True
    x0, y0, x1, y1 = roi
    return x0 <= cx <= x1 and y0 <= cy <= y1


def find_phrase_matches(
    snapshot: OcrSnapshot,
    phrase: str,
    orientation: str | None = None,
    roi: tuple[float, float, float, float] | None = None,
    fuzzy: bool = True,
    exclude_line_substrings: tuple[str, ...] = (),
) -> list[TextMatch]:
    """Locate exact consecutive word spans matching `phrase` within OCR lines."""
    targets = [t for t in re.split(r"\s+", phrase.strip()) if _norm_token(t)]
    if not targets:
        return []
    matches: list[TextMatch] = []
    n = len(targets)
    compact_target = "".join(_norm_loose(t) for t in targets)
    excludes = tuple(s.lower() for s in exclude_line_substrings if s)

    for line in snapshot.all_lines(orientation):
        if excludes and any(ex in line.text.lower() for ex in excludes):
            continue
        words = line.words
        if not words:
            continue
        # 1. Exact consecutive word-span matching (preferred: isolates 'MCP Bridge' from 'Animation MCP Bridge').
        for i in range(0, len(words) - n + 1):
            span = words[i : i + n]
            scores = [_tokens_match(span[k].text, targets[k], fuzzy=fuzzy) for k in range(n)]
            if all(s > 0.0 for s in scores):
                x0 = min(w.x for w in span)
                y0 = min(w.y for w in span)
                x1 = max(w.x1 for w in span)
                y1 = max(w.y1 for w in span)
                cx = (x0 + x1) / 2.0
                cy = (y0 + y1) / 2.0
                if _in_roi(cx, cy, roi):
                    matches.append(
                        TextMatch(
                            phrase=phrase,
                            matched_text=" ".join(w.text for w in span),
                            orientation=line.orientation,
                            x=round(x0, 2),
                            y=round(y0, 2),
                            w=round(x1 - x0, 2),
                            h=round(y1 - y0, 2),
                            score=round(sum(scores) / len(scores), 3),
                        )
                    )
        # 2. Fallback: OCR sometimes merges or splits adjacent tokens (e.g. 'Add-ons' -> 'Add' + 'ons' or 'Addons').
        if fuzzy and len(compact_target) >= 4:
            for i in range(len(words)):
                acc = ""
                for j in range(i, min(len(words), i + n + 2)):
                    acc += _norm_loose(words[j].text)
                    if acc == compact_target:
                        span = words[i : j + 1]
                        x0 = min(w.x for w in span)
                        y0 = min(w.y for w in span)
                        x1 = max(w.x1 for w in span)
                        y1 = max(w.y1 for w in span)
                        cx = (x0 + x1) / 2.0
                        cy = (y0 + y1) / 2.0
                        if _in_roi(cx, cy, roi):
                            matches.append(
                                TextMatch(
                                    phrase=phrase,
                                    matched_text=" ".join(w.text for w in span),
                                    orientation=line.orientation,
                                    x=round(x0, 2),
                                    y=round(y0, 2),
                                    w=round(x1 - x0, 2),
                                    h=round(y1 - y0, 2),
                                    score=0.88,
                                )
                            )
                        break
                    if len(acc) > len(compact_target) + 2:
                        break

    # Deduplicate overlapping spans, keeping highest score.
    matches.sort(key=lambda m: (-m.score, m.y, m.x))
    deduped: list[TextMatch] = []
    for cand in matches:
        duplicate = False
        for kept in deduped:
            if (
                kept.orientation == cand.orientation
                and abs(kept.cx - cand.cx) < 8.0
                and abs(kept.cy - cand.cy) < 8.0
            ):
                duplicate = True
                break
        if not duplicate:
            deduped.append(cand)
    return deduped


def _scale_roi(roi: tuple[float, float, float, float], scale: float) -> tuple[float, float, float, float]:
    return (roi[0] * scale, roi[1] * scale, roi[2] * scale, roi[3] * scale)


def _derive_panel_roi(
    snap: OcrSnapshot,
    scale: float,
) -> tuple[int, int, int, int]:
    """Compute an integer pixel ROI enclosing the MCP Bridge sidebar panel for localized MAE diffing."""
    anchors: list[TextMatch] = []
    for phrase in ("Rust MCP Bridge", "Status Running", "Status Stopped", "Start MCP Bridge", "Stop MCP Bridge"):
        anchors.extend(find_phrase_matches(snap, phrase, orientation="horizontal"))
    if anchors:
        pad_x = int(round(36 * scale))
        pad_y = int(round(28 * scale))
        x0 = max(0, int(min(m.x for m in anchors)) - pad_x)
        y0 = max(0, int(min(m.y for m in anchors)) - pad_y)
        x1 = min(snap.width, int(max(m.x + m.w for m in anchors)) + pad_x)
        y1 = min(snap.height, int(max(m.y + m.h for m in anchors)) + int(round(48 * scale)))
        if x1 > x0 and y1 > y0:
            return (x0, y0, x1, y1)
    return (int(snap.width * 0.55), int(snap.height * 0.10), int(snap.width * 0.90), int(snap.height * 0.45))


def check_token_leak(ocr_text: str, secret_token: str, min_leak_len: int = 16) -> tuple[bool, str]:
    """Return (leaked, detail). Fails if >= min_leak_len hex chars or any 8-char tail slice leaks."""
    if not secret_token or len(secret_token) < min_leak_len:
        return (False, "no_secret_token")
    # Normalize dark-theme OCR confusions (o->0, l/i->1) before filtering to hex digits.
    norm_ocr = ocr_text.lower().replace("o", "0").replace("l", "1").replace("i", "1")
    compact_ocr = re.sub(r"[^a-f0-9]+", "", norm_ocr)
    token_low = secret_token.lower()
    if token_low in compact_ocr:
        return (True, "full_token_visible_in_ocr")
    if token_low[:min_leak_len] in compact_ocr:
        return (True, f"token_prefix_{min_leak_len}_visible")
    # Strip at most ONE occurrence of the intentional 10-char masked prefix before sliding across
    # the remaining tail, so a token whose tail happens to repeat part of the prefix does not
    # false-positive when properly masked, while any leaked tail (even with OCR noise) is caught.
    without_masked_prefix = compact_ocr.replace(token_low[:10], "", 1)
    tail = token_low[10:]
    win = max(6, min(8, min_leak_len - 10))
    for i in range(0, max(0, len(tail) - win + 1)):
        sub = tail[i : i + win]
        if sub in without_masked_prefix:
            return (True, f"token_tail_substring_visible:{sub}@{10 + i}")
    return (False, "masked_ok")


def evaluate_panel_state(
    snapshot: OcrSnapshot,
    expected_state: str,
    expected_port: int | None = None,
    secret_token: str | None = None,
    panel_roi: tuple[float, float, float, float] | None = None,
) -> OracleCheckResult:
    """Visual oracle for View3D > Sidebar > MCP Bridge panel."""
    if expected_state not in ("running", "stopped"):
        raise ValueError(f"unsupported expected_state: {expected_state!r}")
    reasons: list[str] = []
    matched: dict[str, Any] = {}

    full_h_text = snapshot.full_text("horizontal")
    compact_h = re.sub(r"\s+", " ", full_h_text)

    running_m = find_phrase_matches(snapshot, "Status Running", orientation="horizontal", roi=panel_roi)
    stopped_m = find_phrase_matches(snapshot, "Status Stopped", orientation="horizontal", roi=panel_roi)
    start_btn = find_phrase_matches(snapshot, "Start MCP Bridge", orientation="horizontal", roi=panel_roi)
    stop_btn = find_phrase_matches(snapshot, "Stop MCP Bridge", orientation="horizontal", roi=panel_roi)

    if running_m:
        matched["status_running"] = running_m[0].__dict__
    if stopped_m:
        matched["status_stopped"] = stopped_m[0].__dict__
    if start_btn:
        matched["start_button"] = start_btn[0].__dict__
    if stop_btn:
        matched["stop_button"] = stop_btn[0].__dict__

    if expected_state == "running":
        if not running_m:
            reasons.append("missing 'Status: Running' label in panel OCR")
        if stopped_m:
            reasons.append("unexpected 'Status: Stopped' label while expecting Running")
        if not stop_btn:
            reasons.append("missing 'Stop MCP Bridge' button in panel OCR")
        if start_btn:
            reasons.append("unexpected 'Start MCP Bridge' button while expecting Running")
        if expected_port is not None:
            port_str = str(expected_port)
            digits_only = re.sub(r"[^0-9]+", " ", compact_h)
            if port_str not in digits_only:
                reasons.append(f"expected port {port_str} not visible in horizontal OCR")
            else:
                matched["port_visible"] = port_str
        if secret_token:
            leaked, leak_detail = check_token_leak(compact_h, secret_token)
            if leaked:
                reasons.append(f"SECURITY VIOLATION: {leak_detail}")
            else:
                matched["token_mask_guard"] = leak_detail
            token_label = find_phrase_matches(snapshot, "Token", orientation="horizontal", roi=panel_roi)
            if not token_label:
                reasons.append("missing 'Token:' label while Running")
            else:
                matched["token_label"] = token_label[0].__dict__
                # Check that at least 6 of the first 10 chars match (OCR tolerant on 0/O, 1/l).
                prefix10 = _norm_loose(secret_token[:10])
                compact_loose = _norm_loose(compact_h)
                if prefix10[:6] not in compact_loose:
                    reasons.append(
                        f"masked token prefix '{secret_token[:10]}...' not recognizable in OCR"
                    )
                else:
                    matched["token_prefix_visible"] = secret_token[:10]
    else:
        if not stopped_m:
            reasons.append("missing 'Status: Stopped' label in panel OCR")
        if running_m:
            reasons.append("unexpected 'Status: Running' label while expecting Stopped")
        if not start_btn:
            reasons.append("missing 'Start MCP Bridge' button in panel OCR")
        if stop_btn:
            reasons.append("unexpected 'Stop MCP Bridge' button while expecting Stopped")

    return OracleCheckResult(
        passed=len(reasons) == 0,
        expected_state=expected_state,
        reasons=reasons,
        matched=matched,
    )


def _decode_png_rgb_stdlib(path: Path) -> tuple[int, int, bytes]:
    """Decode an 8-bit RGB/RGBA PNG using stdlib only (fallback when Pillow is absent)."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"not a PNG file: {path}")
    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: list[bytes] = []
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
            if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
                raise ValueError(f"unsupported PNG format depth={bit_depth} type={color_type}")
        elif ctype == b"IDAT":
            idat_chunks.append(chunk)
        elif ctype == b"IEND":
            break
    raw = zlib.decompress(b"".join(idat_chunks))
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    out = bytearray(width * height * 3)
    prev = bytearray(stride)
    idx = 0
    for y in range(height):
        flt = raw[idx]
        idx += 1
        row = bytearray(raw[idx : idx + stride])
        idx += stride
        if flt == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif flt == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif flt == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif flt == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        prev = row
        row_out_base = y * width * 3
        if bpp == 3:
            out[row_out_base : row_out_base + width * 3] = row
        else:
            for x in range(width):
                out[row_out_base + x * 3 : row_out_base + x * 3 + 3] = row[x * 4 : x * 4 + 3]
    return width, height, bytes(out)


def compute_png_roi_mae(
    png_a: Path,
    png_b: Path,
    roi: tuple[int, int, int, int] | None = None,
) -> float:
    """Compute Mean Absolute Error (0..255) between two PNGs over an optional (x0, y0, x1, y1) ROI."""
    try:
        from PIL import Image  # type: ignore

        with Image.open(png_a) as im_a, Image.open(png_b) as im_b:
            rgb_a = im_a.convert("RGB")
            rgb_b = im_b.convert("RGB")
            if rgb_a.size != rgb_b.size:
                rgb_b = rgb_b.resize(rgb_a.size)
            if roi is not None:
                x0 = max(0, min(rgb_a.width - 1, roi[0]))
                y0 = max(0, min(rgb_a.height - 1, roi[1]))
                x1 = max(x0 + 1, min(rgb_a.width, roi[2]))
                y1 = max(y0 + 1, min(rgb_a.height, roi[3]))
                rgb_a = rgb_a.crop((x0, y0, x1, y1))
                rgb_b = rgb_b.crop((x0, y0, x1, y1))
            ba = rgb_a.tobytes()
            bb = rgb_b.tobytes()
    except ImportError:
        wa, ha, ba = _decode_png_rgb_stdlib(png_a)
        wb, hb, bb = _decode_png_rgb_stdlib(png_b)
        if (wa, ha) != (wb, hb):
            raise ValueError(f"PNG dimensions differ: {(wa, ha)} vs {(wb, hb)}")
        if roi is not None:
            x0 = max(0, min(wa - 1, roi[0]))
            y0 = max(0, min(ha - 1, roi[1]))
            x1 = max(x0 + 1, min(wa, roi[2]))
            y1 = max(y0 + 1, min(ha, roi[3]))
            sa = bytearray()
            sb = bytearray()
            for y in range(y0, y1):
                start = (y * wa + x0) * 3
                end = (y * wa + x1) * 3
                sa.extend(ba[start:end])
                sb.extend(bb[start:end])
            ba, bb = bytes(sa), bytes(sb)
    if not ba:
        return 0.0
    total = sum(abs(a - b) for a, b in zip(ba, bb))
    return round(total / len(ba), 4)


def draw_annotated_overlay(
    src_png: Path,
    out_png: Path,
    snapshot: OcrSnapshot,
    target: TextMatch | None = None,
    click_px: tuple[float, float] | None = None,
    banner: str = "",
) -> bool:
    """Save an annotated debug PNG showing OCR spans, highlighted target box, and click crosshair."""
    try:
        from PIL import Image, ImageDraw  # type: ignore
    except ImportError:
        return False
    with Image.open(src_png) as im:
        canvas = im.convert("RGB")
    draw = ImageDraw.Draw(canvas)
    for line in snapshot.horizontal:
        x, y, w, h = line.bbox
        draw.rectangle([x, y, x + w, y + h], outline=(80, 170, 255), width=1)
    for line in snapshot.vertical:
        x, y, w, h = line.bbox
        draw.rectangle([x, y, x + w, y + h], outline=(180, 120, 255), width=1)
    if target is not None:
        draw.rectangle(
            [target.x - 2, target.y - 2, target.x + target.w + 2, target.y + target.h + 2],
            outline=(0, 255, 110),
            width=3,
        )
    if click_px is not None:
        cx, cy = click_px
        draw.ellipse([cx - 8, cy - 8, cx + 8, cy + 8], outline=(255, 50, 50), width=3)
        draw.line([cx - 14, cy, cx + 14, cy], fill=(255, 50, 50), width=2)
        draw.line([cx, cy - 14, cx, cy + 14], fill=(255, 50, 50), width=2)
    if banner:
        draw.rectangle([0, 0, canvas.width, 22], fill=(20, 20, 24))
        draw.text((8, 4), banner[:160], fill=(240, 245, 255))
    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)
    return True


_WINRT_OCR_PS = r"""
param([Parameter(Mandatory=$true)][string]$ImagePath, [int]$Scale = 2)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime]
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $netTask = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}
function Invoke-WinRtOcr([string]$FilePath) {
    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($FilePath)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    try {
        $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        $sb = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -eq $engine) { throw 'WinRT OcrEngine unavailable for user profile languages' }
        $res = Await ($engine.RecognizeAsync($sb)) ([Windows.Media.Ocr.OcrResult])
        $linesOut = @()
        foreach ($line in @($res.Lines)) {
            $wordsOut = @()
            foreach ($w in @($line.Words)) {
                $r = $w.BoundingRect
                $wordsOut += [PSCustomObject]@{
                    text = $w.Text
                    x = [math]::Round($r.X, 2)
                    y = [math]::Round($r.Y, 2)
                    w = [math]::Round($r.Width, 2)
                    h = [math]::Round($r.Height, 2)
                }
            }
            $linesOut += [PSCustomObject]@{ text = $line.Text; words = $wordsOut }
        }
        return ,$linesOut
    } finally {
        $stream.Dispose()
    }
}
$resolved = (Resolve-Path -LiteralPath $ImagePath).Path
$bmp = New-Object System.Drawing.Bitmap($resolved)
$origW = $bmp.Width
$origH = $bmp.Height
$uid = [Guid]::NewGuid().ToString('N')
$tmpH = Join-Path $env:TEMP "bmb_ocr_h_${uid}.png"
$tmpV = Join-Path $env:TEMP "bmb_ocr_v_${uid}.png"
try {
    $upH = New-Object System.Drawing.Bitmap(($origW * $Scale), ($origH * $Scale))
    $gH = [System.Drawing.Graphics]::FromImage($upH)
    $gH.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $gH.DrawImage($bmp, 0, 0, $upH.Width, $upH.Height)
    $gH.Dispose()
    $upH.Save($tmpH, [System.Drawing.Imaging.ImageFormat]::Png)
    $upH.Dispose()

    $rotBmp = New-Object System.Drawing.Bitmap($resolved)
    $rotBmp.RotateFlip([System.Drawing.RotateFlipType]::Rotate270FlipNone)
    $upV = New-Object System.Drawing.Bitmap(($rotBmp.Width * $Scale), ($rotBmp.Height * $Scale))
    $gV = [System.Drawing.Graphics]::FromImage($upV)
    $gV.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
    $gV.DrawImage($rotBmp, 0, 0, $upV.Width, $upV.Height)
    $gV.Dispose()
    $rotBmp.Dispose()
    $upV.Save($tmpV, [System.Drawing.Imaging.ImageFormat]::Png)
    $upV.Dispose()
    $bmp.Dispose()

    $hLines = Invoke-WinRtOcr $tmpH
    $vLines = Invoke-WinRtOcr $tmpV
    $payload = [PSCustomObject]@{
        width = $origW
        height = $origH
        scale = $Scale
        horizontal = $hLines
        vertical = $vLines
    }
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    Write-Output ($payload | ConvertTo-Json -Depth 6 -Compress)
} finally {
    Remove-Item $tmpH, $tmpV -ErrorAction SilentlyContinue
}
"""


class WinRtOcrEngine:
    """Dual-orientation (0 deg + 270 deg CCW) Windows WinRT OCR runner with zero pip dependencies."""

    def __init__(self, scale: int = 2) -> None:
        self.scale = max(1, scale)
        self._script_path: Path | None = None

    def _ensure_script(self) -> Path:
        if self._script_path is None or not self._script_path.is_file():
            fd, raw_path = tempfile.mkstemp(prefix="bmb_winrt_ocr_", suffix=".ps1")
            os.close(fd)
            path = Path(raw_path)
            path.write_text(_WINRT_OCR_PS, encoding="utf-8")
            self._script_path = path
        return self._script_path

    def close(self) -> None:
        if self._script_path is not None:
            try:
                self._script_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._script_path = None

    def scan(self, image_path: Path) -> OcrSnapshot:
        script = self._ensure_script()
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
                "-ImagePath",
                str(image_path),
                "-Scale",
                str(self.scale),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"WinRT OCR failed (exit={proc.returncode}): {proc.stderr.strip()}")
        raw_out = proc.stdout.strip()
        if not raw_out:
            raise RuntimeError("WinRT OCR returned empty stdout")
        data = json.loads(raw_out.splitlines()[-1])
        width = int(data["width"])
        height = int(data["height"])
        scale = float(data["scale"])

        h_lines: list[OcrLine] = []
        for raw_line in data.get("horizontal") or []:
            if not isinstance(raw_line, dict):
                continue
            words_raw = raw_line.get("words") or []
            if isinstance(words_raw, dict):
                words_raw = [words_raw]
            words = tuple(
                OcrWord(
                    text=str(w["text"]),
                    x=round(float(w["x"]) / scale, 2),
                    y=round(float(w["y"]) / scale, 2),
                    w=round(float(w["w"]) / scale, 2),
                    h=round(float(w["h"]) / scale, 2),
                )
                for w in words_raw
                if isinstance(w, dict)
            )
            if words:
                h_lines.append(OcrLine(text=str(raw_line.get("text", "")), orientation="horizontal", words=words))

        v_lines: list[OcrLine] = []
        for raw_line in data.get("vertical") or []:
            if not isinstance(raw_line, dict):
                continue
            words_raw = raw_line.get("words") or []
            if isinstance(words_raw, dict):
                words_raw = [words_raw]
            words_list: list[OcrWord] = []
            for w in words_raw:
                if not isinstance(w, dict):
                    continue
                ox, oy, ow, oh = map_rot270_box_to_orig(
                    float(w["x"]),
                    float(w["y"]),
                    float(w["w"]),
                    float(w["h"]),
                    orig_width=float(width),
                    scale=scale,
                )
                words_list.append(OcrWord(text=str(w["text"]), x=ox, y=oy, w=ow, h=oh))
            if words_list:
                v_lines.append(
                    OcrLine(text=str(raw_line.get("text", "")), orientation="vertical", words=tuple(words_list))
                )

        return OcrSnapshot(
            width=width,
            height=height,
            horizontal=tuple(h_lines),
            vertical=tuple(v_lines),
        )


def _extract_screenshot(payload: dict[str, Any], dest_png: Path) -> tuple[Path, float]:
    """Extract screenshot file and scale from an `orca computer ... --json` response."""
    result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
    shot = result.get("screenshot") if isinstance(result, dict) else None
    if not isinstance(shot, dict):
        raise RuntimeError(f"orca computer response missing screenshot metadata: {json.dumps(payload)[:400]}")
    scale = float(shot.get("scale", 1.0) or 1.0)
    dest_png.parent.mkdir(parents=True, exist_ok=True)
    src_path = shot.get("path")
    if isinstance(src_path, str) and Path(src_path).is_file():
        shutil.copy2(src_path, dest_png)
        return dest_png, scale
    b64_data = shot.get("data")
    if isinstance(b64_data, str) and b64_data:
        dest_png.write_bytes(base64.b64decode(b64_data))
        return dest_png, scale
    raise RuntimeError(f"orca computer screenshot had neither path nor base64 data: {shot}")


class OrcaComputerClient:
    """Thin typed wrapper over `orca computer` enforcing foreground-consent safety."""

    def __init__(
        self,
        orca_exe: Path,
        app: str,
        allow_foreground: bool = False,
        window_id: str | None = None,
    ) -> None:
        self.orca_exe = orca_exe
        self.app = app
        self.allow_foreground = allow_foreground
        self.window_id = window_id
        self.action_log: list[dict[str, Any]] = []

    def _run(self, args: list[str], needs_foreground: bool = False, timeout: int = 30) -> dict[str, Any]:
        cmd = [str(self.orca_exe), "computer"] + args
        if needs_foreground:
            if not self.allow_foreground:
                raise ForegroundPermissionError(
                    "Refused to pass --restore-window without explicit --allow-foreground consent"
                )
            cmd.append("--restore-window")
        cmd.append("--json")
        started = time.monotonic()
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        elapsed = round(time.monotonic() - started, 3)
        raw = proc.stdout.strip()
        payload: dict[str, Any] = {}
        if raw:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw_stdout": raw}
        entry = {
            "cmd": args[:4],
            "needs_foreground": needs_foreground,
            "exit_code": proc.returncode,
            "elapsed_s": elapsed,
            "ok": payload.get("ok"),
            "error": payload.get("error"),
        }
        self.action_log.append(entry)
        if proc.returncode != 0 or payload.get("ok") is False:
            raise RuntimeError(
                f"orca computer failed (exit={proc.returncode}): {payload or proc.stderr.strip()}"
            )
        return payload

    def _window_args(self) -> list[str]:
        return ["--window-id", self.window_id] if self.window_id else []

    def capabilities(self) -> dict[str, Any]:
        return self._run(["capabilities"], needs_foreground=False)

    def list_windows(self) -> list[dict[str, Any]]:
        payload = self._run(["list-windows", "--app", self.app], needs_foreground=False)
        result = payload.get("result") or {}
        windows = result.get("windows")
        return windows if isinstance(windows, list) else []

    def get_app_state(self, dest_png: Path) -> tuple[dict[str, Any], Path, float]:
        payload = self._run(
            ["get-app-state", "--app", self.app, *self._window_args()],
            needs_foreground=False,
        )
        png, scale = _extract_screenshot(payload, dest_png)
        return payload, png, scale

    def click_xy(self, x: int, y: int, dest_png: Path, click_count: int = 1) -> tuple[dict[str, Any], Path, float]:
        args = [
            "click",
            "--app",
            self.app,
            "--x",
            str(x),
            "--y",
            str(y),
            *self._window_args(),
        ]
        if click_count != 1:
            args.extend(["--click-count", str(click_count)])
        payload = self._run(args, needs_foreground=True)
        png, scale = _extract_screenshot(payload, dest_png)
        return payload, png, scale

    def press_key(self, key: str, dest_png: Path) -> tuple[dict[str, Any], Path, float]:
        payload = self._run(
            ["press-key", "--app", self.app, "--key", key, *self._window_args()],
            needs_foreground=True,
        )
        png, scale = _extract_screenshot(payload, dest_png)
        return payload, png, scale

    def hotkey(self, combo: str, dest_png: Path) -> tuple[dict[str, Any], Path, float]:
        payload = self._run(
            ["hotkey", "--app", self.app, "--key", combo, *self._window_args()],
            needs_foreground=True,
        )
        png, scale = _extract_screenshot(payload, dest_png)
        return payload, png, scale

    def type_text(self, text: str, dest_png: Path) -> tuple[dict[str, Any], Path, float]:
        payload = self._run(
            ["type-text", "--app", self.app, "--text", text, *self._window_args()],
            needs_foreground=True,
        )
        png, scale = _extract_screenshot(payload, dest_png)
        return payload, png, scale


class McpStdioClient:
    """Real stdio JSON-RPC 2.0 client for blender-mcp.exe."""

    def __init__(self, mcp_bin: Path, env: dict[str, str]) -> None:
        self.mcp_bin = mcp_bin
        self.env = env
        self._proc: subprocess.Popen[str] | None = None
        self._req_id = 0

    def __enter__(self) -> McpStdioClient:
        self._proc = subprocess.Popen(
            [str(self.mcp_bin)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
        )
        try:
            self._rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "gui-cu-driver", "version": "1.0.0"},
                },
            )
            self._notify("notifications/initialized", {})
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_: Any) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self._proc.stdin.flush()

    def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._req_id += 1
        req_id = self._req_id
        self._proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
        )
        self._proc.stdin.flush()
        while True:
            line = self._proc.stdout.readline()
            if not line:
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"blender-mcp exited while waiting for {method}: {err[:500]}")
            msg = json.loads(line)
            if msg.get("id") == req_id:
                return msg

    def call_tool(self, name: str, arguments: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        resp = self._rpc("tools/call", {"name": name, "arguments": arguments})
        if "error" in resp:
            return False, resp["error"]
        result = resp.get("result") or {}
        is_error = bool(result.get("isError", False))
        content = result.get("content") or []
        text = content[0].get("text", "") if content and isinstance(content[0], dict) else ""
        try:
            parsed = json.loads(text) if text else {}
        except json.JSONDecodeError:
            parsed = {"raw_text": text}
        return (not is_error), parsed


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def is_tcp_listening(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def read_instance_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def wait_until(predicate, timeout_s: float, interval_s: float = 0.25):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval_s)
    return predicate()


def wait_for_window(
    cu: OrcaComputerClient,
    proc: subprocess.Popen[Any],
    timeout_s: float = 30.0,
) -> list[dict[str, Any]]:
    """Poll until the spawned GUI Blender PID exposes a visible top-level window."""
    deadline = time.monotonic() + timeout_s
    last_err = ""
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            raise RuntimeError(f"GUI Blender process exited early with code {rc} before window appeared")
        try:
            windows = cu.list_windows()
            if windows:
                time.sleep(1.0)
                return windows
        except RuntimeError as exc:
            msg = str(exc)
            last_err = msg
            if "app_not_found" not in msg and "window_not_found" not in msg and "window_not_responding" not in msg:
                raise
        time.sleep(0.5)
    raise RuntimeError(f"Timed out waiting for GUI Blender window for {cu.app}: {last_err}")


def terminate_pid(proc: subprocess.Popen[Any] | None, timeout_s: float = 8.0) -> bool:
    if proc is None:
        return True
    if proc.poll() is not None:
        return True
    try:
        proc.terminate()
        proc.wait(timeout=timeout_s)
        return True
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=5.0)
            return True
        except Exception:
            return False


class IsolatedBlenderGuiSession:
    """Manages an isolated GUI Blender 5.2 profile with zero mutation of user APPDATA."""

    def __init__(self, work_root: Path, blender_exe: Path, port: int) -> None:
        self.work_root = work_root
        self.blender_exe = blender_exe
        self.port = port
        self.appdata = work_root / "appdata"
        self.config_dir = self.appdata / "Blender Foundation" / "Blender" / "5.2" / "config"
        self.scripts_dir = self.appdata / "Blender Foundation" / "Blender" / "5.2" / "scripts"
        self.files_dir = work_root / "files"
        self.instance_file = work_root / "instance.json"
        self.proc: subprocess.Popen[str] | None = None
        for d in (self.appdata, self.config_dir, self.scripts_dir, self.files_dir):
            d.mkdir(parents=True, exist_ok=True)

    def install_addon(self) -> Path:
        return verify_gui_addon.install_addon(self.appdata)

    def make_env(self) -> dict[str, str]:
        env = os.environ.copy()
        # Strip inherited bridge overrides so a dead GUI bridge can never be masked by
        # headless auto-launch or a pre-set static token.
        for key in (
            "BLENDER_MCP_TOKEN",
            "BLENDER_LAUNCHER",
            "BLENDER_BRIDGE_SCRIPT",
            "BLENDER_FACTORY_STARTUP",
        ):
            env.pop(key, None)
        env["APPDATA"] = str(self.appdata)
        env["BLENDER_USER_CONFIG"] = str(self.config_dir)
        env["BLENDER_USER_SCRIPTS"] = str(self.scripts_dir)
        env["BLENDER_HOST"] = "127.0.0.1"
        env["BLENDER_PORT"] = str(self.port)
        env["BLENDER_AUTO_LAUNCH"] = "none"
        env["BLENDER_MCP_INSTANCE_FILE"] = str(self.instance_file)
        env["BLENDER_MCP_ROOTS"] = str(self.files_dir)
        env["BLENDER_ALLOW_EXEC_BPY"] = "false"
        env["BLENDER_EXECUTABLE"] = str(self.blender_exe)
        return env

    def launch(self, log_path: Path) -> subprocess.Popen[str]:
        x, y, w, h = WINDOW_GEOMETRY
        with log_path.open("w", encoding="utf-8", errors="replace") as log_file:
            self.proc = subprocess.Popen(
                [
                    str(self.blender_exe),
                    "--window-geometry",
                    str(x),
                    str(y),
                    str(w),
                    str(h),
                ],
                env=self.make_env(),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                text=True,
            )
        return self.proc

    def stop(self) -> bool:
        ok = terminate_pid(self.proc)
        self.proc = None
        return ok


def run_doctor(blender_exe: Path, orca_exe: Path, mcp_bin: Path) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    checks["blender_exists"] = blender_exe.is_file()
    checks["mcp_bin_exists"] = mcp_bin.is_file()
    checks["orca_exists"] = orca_exe.is_file()
    checks["addon_source_errors"] = verify_gui_addon.check_source()

    if orca_exe.is_file():
        client = OrcaComputerClient(orca_exe, app="none", allow_foreground=False)
        try:
            caps = client.capabilities()
            checks["orca_capabilities"] = caps.get("result", caps)
        except Exception as exc:
            checks["orca_capabilities_error"] = str(exc)

    # Verify WinRT OCR can initialize by scanning a tiny generated 1-bit/PNG or checking OcrEngine.
    try:
        ps_check = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "$null = [Windows.Media.Ocr.OcrEngine, Windows.Media.Ocr, ContentType=WindowsRuntime]; "
                "$e = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages(); "
                "if ($null -eq $e) { exit 2 } else { Write-Output $e.RecognizerLanguage.LanguageTag }",
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        checks["winrt_ocr_ok"] = ps_check.returncode == 0
        checks["winrt_ocr_lang"] = ps_check.stdout.strip()
    except Exception as exc:
        checks["winrt_ocr_ok"] = False
        checks["winrt_ocr_error"] = str(exc)

    checks["all_ok"] = (
        checks["blender_exists"]
        and checks["mcp_bin_exists"]
        and checks["orca_exists"]
        and not checks["addon_source_errors"]
        and checks["winrt_ocr_ok"]
        and "orca_capabilities_error" not in checks
    )
    return checks


def run_self_test(sample_image: Path | None = None) -> tuple[bool, list[dict[str, Any]]]:
    """Run built-in positive and negative controls for the GUI verifier (offline, zero foreground)."""
    results: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        results.append({"name": name, "passed": ok, "detail": detail})

    # 1. Rotate270 inverse transform accuracy.
    ox, oy, ow, oh = map_rot270_box_to_orig(625.0, 430.0, 124.0, 21.0, orig_width=1116.0, scale=2.0)
    ok_rot = abs(ox - 890.5) < 0.1 and abs(oy - 312.5) < 0.1 and abs(ow - 10.5) < 0.1 and abs(oh - 62.0) < 0.1
    record("rot270_inverse_transform", ok_rot, f"mapped=({ox},{oy},{ow},{oh})")

    # 2. Scale coordinate conversion.
    ax, ay = screenshot_px_to_window_pt(900.0, 450.0, 1.5)
    record("scale_conversion", (ax, ay) == (600, 300), f"pt=({ax},{ay})")

    # 3. Word-span isolation: 'MCP Bridge' inside 'Animation MCP Bridge' must NOT center on 'Animation'.
    synthetic_tab = OcrSnapshot(
        width=1116,
        height=759,
        horizontal=(
            OcrLine(
                text="File Edit Render Window",
                orientation="horizontal",
                words=(
                    OcrWord("File", 39.5, 39.5, 18.5, 8.5),
                    OcrWord("Edit", 73.0, 39.5, 20.5, 8.5),
                    OcrWord("Render", 109.0, 39.5, 37.0, 8.5),
                    OcrWord("Window", 160.5, 39.5, 44.5, 8.5),
                ),
            ),
        ),
        vertical=(
            OcrLine(
                text="Animation MCP Bridge",
                orientation="vertical",
                words=(
                    OcrWord("Animation", 886.5, 237.5, 10.5, 54.0),
                    OcrWord("MCP", 891.0, 312.5, 9.5, 24.5),
                    OcrWord("Bridge", 892.0, 340.5, 9.5, 34.0),
                ),
            ),
        ),
    )
    tab_m = find_phrase_matches(synthetic_tab, "MCP Bridge", orientation="vertical")
    edit_m = find_phrase_matches(synthetic_tab, "Edit", orientation="horizontal")
    ok_span = (
        bool(tab_m)
        and 330.0 <= tab_m[0].cy <= 355.0
        and 890.0 <= tab_m[0].cx <= 902.0
        and bool(edit_m)
        and abs(edit_m[0].cx - 83.25) < 1.0
    )
    record("word_span_isolation", ok_span, f"tab={tab_m[0] if tab_m else None}, edit={edit_m[0] if edit_m else None}")

    # 4. Positive + Negative Control on Running/Stopped visual oracle and 64-char token leak guard.
    secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    running_snap = OcrSnapshot(
        width=1200,
        height=760,
        horizontal=(
            OcrLine("Rust MCP Bridge", "horizontal", (OcrWord("Rust", 700, 110, 30, 12), OcrWord("MCP", 734, 110, 26, 12), OcrWord("Bridge", 764, 110, 40, 12))),
            OcrLine("Status: Running (127.0.0.1:21234)", "horizontal", (OcrWord("Status:", 700, 130, 42, 12), OcrWord("Running", 746, 130, 48, 12), OcrWord("(127.0.0.1:21234)", 798, 130, 90, 12))),
            OcrLine("Token: 0123456789...", "horizontal", (OcrWord("Token:", 700, 150, 38, 12), OcrWord("0123456789...", 742, 150, 72, 12))),
            OcrLine("Stop MCP Bridge", "horizontal", (OcrWord("Stop", 710, 175, 28, 12), OcrWord("MCP", 742, 175, 26, 12), OcrWord("Bridge", 772, 175, 40, 12))),
        ),
        vertical=(),
    )
    leaked_snap = OcrSnapshot(
        width=1200,
        height=760,
        horizontal=running_snap.horizontal[:2]
        + (OcrLine(f"Token: {secret}", "horizontal", (OcrWord("Token:", 700, 150, 38, 12), OcrWord(secret, 742, 150, 220, 12))),)
        + running_snap.horizontal[3:],
        vertical=(),
    )
    stopped_snap = OcrSnapshot(
        width=1200,
        height=760,
        horizontal=(
            OcrLine("Status: Stopped", "horizontal", (OcrWord("Status:", 700, 130, 42, 12), OcrWord("Stopped", 746, 130, 48, 12))),
            OcrLine("Start MCP Bridge", "horizontal", (OcrWord("Start", 710, 175, 30, 12), OcrWord("MCP", 744, 175, 26, 12), OcrWord("Bridge", 774, 175, 40, 12))),
        ),
        vertical=(),
    )

    pos_run = evaluate_panel_state(running_snap, "running", expected_port=21234, secret_token=secret)
    neg_wrong_state = evaluate_panel_state(running_snap, "stopped")
    neg_token_leak = evaluate_panel_state(leaked_snap, "running", expected_port=21234, secret_token=secret)
    neg_wrong_port = evaluate_panel_state(running_snap, "running", expected_port=29999, secret_token=secret)
    pos_stop = evaluate_panel_state(stopped_snap, "stopped")
    neg_stop_as_run = evaluate_panel_state(stopped_snap, "running", expected_port=21234, secret_token=secret)

    record("oracle_running_positive", pos_run.passed, str(pos_run.reasons))
    record("oracle_stopped_positive", pos_stop.passed, str(pos_stop.reasons))
    record("negative_control_wrong_state_rejected", not neg_wrong_state.passed, str(neg_wrong_state.reasons))
    record("negative_control_token_leak_rejected", (not neg_token_leak.passed) and any("SECURITY" in r for r in neg_token_leak.reasons), str(neg_token_leak.reasons))
    record("negative_control_wrong_port_rejected", not neg_wrong_port.passed, str(neg_wrong_port.reasons))
    record("negative_control_stopped_as_running_rejected", not neg_stop_as_run.passed, str(neg_stop_as_run.reasons))

    # 5. Foreground consent safety guard must block --restore-window unless explicitly allowed.
    guard_client = OrcaComputerClient(DEFAULT_ORCA, app="pid:999999", allow_foreground=False)
    blocked = False
    try:
        guard_client._run(["click", "--app", "pid:999999", "--x", "1", "--y", "1"], needs_foreground=True)
    except ForegroundPermissionError:
        blocked = True
    record("foreground_consent_guard", blocked, "blocked_without_allow_foreground=" + str(blocked))

    # 6. Optional real-screenshot WinRT OCR check + negative control (Tool tab screenshot must FAIL running panel check).
    if sample_image is not None and sample_image.is_file():
        ocr = WinRtOcrEngine(scale=2)
        try:
            snap = ocr.scan(sample_image)
        finally:
            ocr.close()
        v_tab = find_phrase_matches(snap, "MCP Bridge", orientation="vertical")
        h_edit = find_phrase_matches(snap, "Edit", orientation="horizontal")
        neg_panel = evaluate_panel_state(snap, "running")
        record("real_screenshot_vertical_tab_ocr", bool(v_tab), f"matches={v_tab[:2]}")
        record("real_screenshot_horizontal_menu_ocr", bool(h_edit), f"matches={h_edit[:2]}")
        record(
            "negative_control_tool_tab_fails_running_panel",
            not neg_panel.passed,
            f"correctly_failed={not neg_panel.passed} reasons={neg_panel.reasons}",
        )

    all_passed = all(r["passed"] for r in results)
    return all_passed, results


def _capture_and_scan(
    cu: OrcaComputerClient,
    ocr: WinRtOcrEngine,
    png_path: Path,
) -> tuple[Path, float, OcrSnapshot]:
    _, saved_png, scale = cu.get_app_state(png_path)
    snap = ocr.scan(saved_png)
    return saved_png, scale, snap


def _click_match(
    cu: OrcaComputerClient,
    match: TextMatch,
    scale: float,
    src_png: Path,
    snap: OcrSnapshot,
    debug_png: Path,
    after_png: Path,
    banner: str,
    dx_px: float = 0.0,
    dy_px: float = 0.0,
) -> tuple[Path, float]:
    px = match.cx + dx_px
    py = match.cy + dy_px
    draw_annotated_overlay(src_png, debug_png, snap, target=match, click_px=(px, py), banner=banner)
    wx, wy = screenshot_px_to_window_pt(px, py, scale)
    _, saved_after, after_scale = cu.click_xy(wx, wy, after_png)
    return saved_after, after_scale


def _dismiss_splash_if_needed(
    cu: OrcaComputerClient,
    ocr: WinRtOcrEngine,
    out_dir: Path,
    prefix: str,
) -> tuple[Path, float, OcrSnapshot]:
    png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"{prefix}_00_initial.png")
    splash_btn_roi = (snap.width * 0.25, snap.height * 0.55, snap.width * 0.75, snap.height * 0.90)
    dismiss_btn: list[TextMatch] = []
    for label in ("Continue", "Save New Settings"):
        dismiss_btn = find_phrase_matches(snap, label, orientation="horizontal", roi=splash_btn_roi)
        if dismiss_btn:
            break
    if dismiss_btn:
        _click_match(
            cu,
            dismiss_btn[0],
            scale,
            png,
            snap,
            out_dir / f"{prefix}_00_click_quicksetup_debug.png",
            out_dir / f"{prefix}_01_after_quicksetup.png",
            banner=f"Dismiss Quick Setup ({dismiss_btn[0].matched_text})",
        )
        time.sleep(0.5)
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"{prefix}_02_post_splash.png")
    else:
        # Click empty upper-left 3D Viewport canvas to both focus window and dismiss standard splash.
        cx, cy = screenshot_px_to_window_pt(snap.width * 0.16, snap.height * 0.28, scale)
        cu.click_xy(cx, cy, out_dir / f"{prefix}_01_after_canvas_click.png")
        time.sleep(0.4)
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"{prefix}_02_post_splash.png")
    return png, scale, snap


def _ensure_mcp_bridge_tab_open(
    cu: OrcaComputerClient,
    ocr: WinRtOcrEngine,
    out_dir: Path,
    step_tag: str,
) -> tuple[Path, float, OcrSnapshot]:
    png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"{step_tag}_before_tab.png")
    # If already on MCP Bridge panel, no tab switch needed.
    if find_phrase_matches(snap, "Rust MCP Bridge", orientation="horizontal"):
        return png, scale, snap

    tab_matches = find_phrase_matches(snap, "MCP Bridge", orientation="vertical")
    if not tab_matches:
        # Try 'n' first (fast when cursor rests inside View3D), then fall back to View > Sidebar menu
        # (immune to resting cursor location and IME state on Windows).
        vx, vy = screenshot_px_to_window_pt(snap.width * 0.35, snap.height * 0.45, scale)
        cu.click_xy(vx, vy, out_dir / f"{step_tag}_focus_view3d.png")
        time.sleep(0.2)
        cu.press_key("n", out_dir / f"{step_tag}_press_n.png")
        time.sleep(0.4)
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"{step_tag}_after_n.png")
        tab_matches = find_phrase_matches(snap, "MCP Bridge", orientation="vertical")

    if not tab_matches:
        view_m = find_phrase_matches(
            snap, "View", orientation="horizontal", roi=_scale_roi((120.0, 50.0, 260.0, 95.0), scale)
        )
        if view_m:
            _click_match(
                cu,
                view_m[0],
                scale,
                png,
                snap,
                out_dir / f"{step_tag}_click_view_menu_debug.png",
                out_dir / f"{step_tag}_view_menu_open.png",
                banner=f"{step_tag}: Open View3D View menu",
            )
            time.sleep(0.35)
            png_m, scale_m, snap_m = _capture_and_scan(cu, ocr, out_dir / f"{step_tag}_view_menu_scan.png")
            sb_m = find_phrase_matches(
                snap_m, "Sidebar", orientation="horizontal", roi=_scale_roi((100.0, 80.0, 420.0, 320.0), scale_m)
            )
            if sb_m:
                _click_match(
                    cu,
                    sb_m[0],
                    scale_m,
                    png_m,
                    snap_m,
                    out_dir / f"{step_tag}_click_sidebar_debug.png",
                    out_dir / f"{step_tag}_after_sidebar_menu.png",
                    banner=f"{step_tag}: Click View > Sidebar",
                )
                time.sleep(0.4)
                png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"{step_tag}_after_sidebar_scan.png")
                tab_matches = find_phrase_matches(snap, "MCP Bridge", orientation="vertical")

    if not tab_matches:
        raise RuntimeError(
            f"[{step_tag}] could not locate vertical 'MCP Bridge' sidebar tab via OCR. "
            f"Vertical lines: {[l.text for l in snap.vertical]}"
        )

    _click_match(
        cu,
        tab_matches[0],
        scale,
        png,
        snap,
        out_dir / f"{step_tag}_click_tab_debug.png",
        out_dir / f"{step_tag}_after_tab_click.png",
        banner=f"{step_tag}: Click vertical MCP Bridge tab",
    )
    time.sleep(0.5)
    return _capture_and_scan(cu, ocr, out_dir / f"{step_tag}_panel_open.png")


def _enable_addon_via_preferences_ui(
    cu: OrcaComputerClient,
    ocr: WinRtOcrEngine,
    session: IsolatedBlenderGuiSession,
    out_dir: Path,
) -> dict[str, Any]:
    """Enable Rust Blender CRUD MCP Bridge using real Computer Use inside main-window Preferences."""
    png, scale, snap = _capture_and_scan(cu, ocr, out_dir / "s1_01_main_ready.png")

    # Anchor Editor Type dropdown to the far left of 'Object Mode' in the 3D Viewport header.
    obj_mode = find_phrase_matches(snap, "Object Mode", orientation="horizontal")
    if not obj_mode:
        raise RuntimeError("Could not locate 'Object Mode' header anchor to open Editor Type menu")
    ed_py = obj_mode[0].cy
    prefs_m: list[TextMatch] = []
    ed_px = 0.0
    ex = ey = 0
    for try_idx, candidate_x in enumerate((max(20.0 * scale, obj_mode[0].x - 52.0 * scale), 28.0 * scale)):
        ed_px = candidate_x
        draw_annotated_overlay(
            png,
            out_dir / f"s1_02_click_editor_type_try{try_idx}_debug.png",
            snap,
            target=obj_mode[0],
            click_px=(ed_px, ed_py),
            banner="S1: Open Editor Type selector -> Preferences",
        )
        ex, ey = screenshot_px_to_window_pt(ed_px, ed_py, scale)
        cu.click_xy(ex, ey, out_dir / f"s1_03_editor_menu_try{try_idx}.png")
        time.sleep(0.4)
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"s1_03_editor_menu_scan_{try_idx}.png")
        prefs_m = find_phrase_matches(snap, "Preferences", orientation="horizontal")
        if prefs_m:
            break
    if not prefs_m:
        raise RuntimeError(
            f"Could not find 'Preferences' in Editor Type menu. Lines: {[l.text for l in snap.horizontal[:25]]}"
        )
    _click_match(
        cu,
        prefs_m[0],
        scale,
        png,
        snap,
        out_dir / "s1_04_click_preferences_debug.png",
        out_dir / "s1_05_preferences_open.png",
        banner="S1: Switch editor to Preferences",
    )
    time.sleep(0.5)
    png, scale, snap = _capture_and_scan(cu, ocr, out_dir / "s1_05_preferences_scan.png")

    addons_m = find_phrase_matches(snap, "Add-ons", orientation="horizontal")
    if not addons_m:
        addons_m = find_phrase_matches(snap, "Addons", orientation="horizontal")
    if not addons_m:
        raise RuntimeError(f"Could not find 'Add-ons' tab in Preferences. Lines: {[l.text for l in snap.horizontal]}")
    _click_match(
        cu,
        addons_m[0],
        scale,
        png,
        snap,
        out_dir / "s1_06_click_addons_debug.png",
        out_dir / "s1_07_addons_open.png",
        banner="S1: Select Preferences > Add-ons",
    )
    time.sleep(0.5)
    png, scale, snap = _capture_and_scan(cu, ocr, out_dir / "s1_07_addons_scan.png")

    # Filter Add-ons via Search box if 'Rust Blender' is not yet visible.
    addon_row = find_phrase_matches(snap, "Rust Blender", orientation="horizontal")
    if not addon_row:
        # Look for Search input inside the Preferences area (left side of main window, y > 60).
        search_roi = (0.0, 50.0, snap.width * 0.80, snap.height * 0.40)
        search_m = find_phrase_matches(snap, "Search", orientation="horizontal", roi=search_roi)
        if not search_m:
            # Fallback: Ctrl+F inside Preferences > Add-ons focuses Search.
            cu.hotkey("CmdOrCtrl+f", out_dir / "s1_08_search_focus.png")
        else:
            _click_match(
                cu,
                search_m[-1],
                scale,
                png,
                snap,
                out_dir / "s1_08_click_search_debug.png",
                out_dir / "s1_08_search_focus.png",
                banner="S1: Focus Add-ons Search box",
            )
        time.sleep(0.3)
        cu.type_text("Rust Blender", out_dir / "s1_09_search_typed.png")
        time.sleep(0.5)
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / "s1_09_addons_filtered.png")
        addon_row = find_phrase_matches(snap, "Rust Blender", orientation="horizontal")

    if not addon_row:
        raise RuntimeError(
            f"Could not locate 'Rust Blender' addon row in Preferences > Add-ons. "
            f"Lines: {[l.text for l in snap.horizontal]}"
        )

    # Locate the left edge of the addon row label ('System:' or 'Rust') and click its enable checkbox.
    row_y0 = addon_row[0].y - 10.0
    row_y1 = addon_row[0].y + addon_row[0].h + 10.0
    row_roi = (0.0, row_y0, addon_row[0].x + 20.0, row_y1)
    sys_m = find_phrase_matches(snap, "System", orientation="horizontal", roi=row_roi)
    label_anchor = sys_m[0] if sys_m else addon_row[0]

    # Closed-loop checkbox click: try standard Blender 5.2 offsets left of the label until instance.json appears.
    enabled = False
    chosen_offset = None
    for idx, dx_pt in enumerate((-12.0, -18.0, -24.0, -8.0)):
        dx = dx_pt * scale
        click_px = max(10.0 * scale, label_anchor.x + dx)
        click_py = label_anchor.cy
        draw_annotated_overlay(
            png,
            out_dir / f"s1_10_enable_checkbox_try{idx}_debug.png",
            snap,
            target=label_anchor,
            click_px=(click_px, click_py),
            banner=f"S1: Click addon checkbox (dx={dx_pt})",
        )
        cx, cy = screenshot_px_to_window_pt(click_px, click_py, scale)
        cu.click_xy(cx, cy, out_dir / f"s1_10_enable_try{idx}.png")
        inst = wait_until(lambda: read_instance_file(session.instance_file), timeout_s=3.5, interval_s=0.25)
        if inst and int(inst.get("port", 0)) == session.port:
            enabled = True
            chosen_offset = dx_pt
            break
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"s1_10_after_try{idx}.png")

    if not enabled:
        raise RuntimeError("Addon checkbox click did not trigger register() / instance.json creation")

    # Explicitly save preferences via Preferences > Save Preferences so userpref.blend persists to disk.
    userpref = session.config_dir / "userpref.blend"
    png, scale, snap = _capture_and_scan(cu, ocr, out_dir / "s1_11_prefs_enabled.png")
    prefs_menu_roi = _scale_roi((60.0, 50.0, 230.0, 95.0), scale)
    prefs_menu_m = find_phrase_matches(snap, "Preferences", orientation="horizontal", roi=prefs_menu_roi)
    pm_click_px: tuple[float, float] | None = None
    pm_target: TextMatch | None = None
    if prefs_menu_m:
        pm_target = prefs_menu_m[0]
        pm_click_px = (pm_target.cx, pm_target.cy)
    else:
        view_m = find_phrase_matches(
            snap, "View", orientation="horizontal", roi=_scale_roi((30.0, 50.0, 120.0, 95.0), scale)
        )
        if view_m:
            pm_target = view_m[0]
            pm_click_px = (pm_target.x + pm_target.w + 36.0 * scale, pm_target.cy)
    if pm_click_px is not None:
        draw_annotated_overlay(
            png,
            out_dir / "s1_11b_click_prefs_menu_debug.png",
            snap,
            target=pm_target,
            click_px=pm_click_px,
            banner="S1: Open Preferences header menu",
        )
        pmx, pmy = screenshot_px_to_window_pt(pm_click_px[0], pm_click_px[1], scale)
        cu.click_xy(pmx, pmy, out_dir / "s1_11b_prefs_menu_open.png")
        time.sleep(0.4)
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / "s1_11b_prefs_menu_scan.png")
        save_pref_m = find_phrase_matches(
            snap,
            "Save Preferences",
            orientation="horizontal",
            roi=_scale_roi((80.0, 95.0, 320.0, 180.0), scale),
            exclude_line_substrings=("auto", "revert", "load"),
        )
        if save_pref_m:
            _click_match(
                cu,
                save_pref_m[0],
                scale,
                png,
                snap,
                out_dir / "s1_11c_click_save_prefs_debug.png",
                out_dir / "s1_11c_after_save_prefs.png",
                banner="S1: Click Save Preferences",
            )
            time.sleep(0.5)
    saved = bool(wait_until(lambda: userpref.is_file(), timeout_s=5.0, interval_s=0.25))

    # Switch Preferences area back to 3D Viewport via its Editor Type dropdown at top-left of the area.
    # Require the 'General' section header inside the popup so we never click the Preferences 'Viewport' tab.
    general_m: list[TextMatch] = []
    for open_try in range(3):
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"s1_11d_before_back_menu_{open_try}.png")
        draw_annotated_overlay(
            png,
            out_dir / f"s1_12_back_to_view3d_menu_debug_{open_try}.png",
            snap,
            click_px=(ed_px, ed_py),
            banner=f"S1: Re-open Editor Type menu -> 3D Viewport (try {open_try})",
        )
        cu.click_xy(ex, ey, out_dir / f"s1_12_back_menu_{open_try}.png")
        time.sleep(0.35)
        png, scale, snap = _capture_and_scan(cu, ocr, out_dir / f"s1_12_back_menu_scan_{open_try}.png")
        general_m = find_phrase_matches(
            snap, "General", orientation="horizontal", roi=_scale_roi((0.0, 60.0, 220.0, 130.0), scale)
        )
        if general_m:
            break
    if not general_m:
        raise RuntimeError(
            f"Editor Type popup menu did not stay open ('General' missing). Lines: {[l.text for l in snap.horizontal[:25]]}"
        )
    # Restrict strictly to the first row under 'General' so Preferences' 'Viewport' tab is excluded.
    v3d_roi = (0.0, general_m[0].y + 12.0 * scale, 230.0 * scale, general_m[0].y + 46.0 * scale)
    v3d_m: list[TextMatch] = []
    for cand_phrase in ("3D Viewport", "30 Viewport", "Viewport", "Shift F5"):
        v3d_m = find_phrase_matches(snap, cand_phrase, orientation="horizontal", roi=v3d_roi)
        if v3d_m:
            break
    if v3d_m:
        v3d_px = (min(v3d_m[0].cx, 120.0 * scale), v3d_m[0].cy)
        v3d_target: TextMatch | None = v3d_m[0]
    else:
        v3d_px = (general_m[0].x + 50.0 * scale, general_m[0].y + 32.0 * scale)
        v3d_target = general_m[0]
    draw_annotated_overlay(
        png,
        out_dir / "s1_13_click_3d_viewport_debug.png",
        snap,
        target=v3d_target,
        click_px=v3d_px,
        banner="S1: Switch editor back to 3D Viewport",
    )
    vx, vy = screenshot_px_to_window_pt(v3d_px[0], v3d_px[1], scale)
    cu.click_xy(vx, vy, out_dir / "s1_14_back_in_view3d.png")
    time.sleep(0.4)
    _, _, post_v3d_snap = _capture_and_scan(cu, ocr, out_dir / "s1_14_back_in_view3d_scan.png")
    if not find_phrase_matches(post_v3d_snap, "Object Mode", orientation="horizontal"):
        # Re-open the Editor Type menu and immediately click the verified '3D Viewport' row (zero OCR delay).
        cu.click_xy(ex, ey, out_dir / "s1_14b_reopen_editor_menu.png")
        time.sleep(0.15)
        cu.click_xy(vx, vy, out_dir / "s1_14c_click_3d_viewport_fast.png")
        time.sleep(0.5)
        _, _, post_v3d_snap = _capture_and_scan(cu, ocr, out_dir / "s1_14d_verify_view3d.png")
        if not find_phrase_matches(post_v3d_snap, "Object Mode", orientation="horizontal"):
            # Fallback: focus empty background inside Preferences and press Shift+F5 (3D Viewport).
            cu.click_xy(500, 560, out_dir / "s1_14e_focus_prefs_area.png")
            time.sleep(0.15)
            cu.hotkey("Shift+F5", out_dir / "s1_14f_shift_f5_view3d.png")
            time.sleep(0.5)
            _, _, post_v3d_snap = _capture_and_scan(cu, ocr, out_dir / "s1_14g_verify_view3d_hotkey.png")
            if not find_phrase_matches(post_v3d_snap, "Object Mode", orientation="horizontal"):
                raise RuntimeError("Failed to return from Preferences editor to 3D Viewport")
    saved = saved or bool(wait_until(lambda: userpref.is_file(), timeout_s=4.0, interval_s=0.25))
    return {
        "addon_enabled_via_ui": True,
        "checkbox_dx_px": chosen_offset,
        "userpref_saved": saved,
        "userpref_path": str(userpref),
    }


def run_gui_journey(
    blender_exe: Path,
    orca_exe: Path,
    mcp_bin: Path,
    out_dir: Path,
    allow_foreground: bool,
) -> dict[str, Any]:
    if not allow_foreground:
        raise ForegroundPermissionError(
            "Live GUI Computer-Use execution on Windows requires --allow-foreground after explicit user consent"
        )
    out_dir.mkdir(parents=True, exist_ok=True)
    port = pick_free_port()
    session = IsolatedBlenderGuiSession(out_dir / "workspace", blender_exe, port)
    installed_path = session.install_addon()
    ocr = WinRtOcrEngine(scale=2)
    report: dict[str, Any] = {
        "started_at": iso_now(),
        "blender": str(blender_exe),
        "mcp_bin": str(mcp_bin),
        "port": port,
        "installed_addon": str(installed_path),
        "steps": [],
        "passed": False,
    }

    def add_step(name: str, passed: bool, details: dict[str, Any]) -> None:
        report["steps"].append({"name": name, "passed": passed, "details": details, "at": iso_now()})
        if not passed:
            raise AssertionError(f"Step {name} failed: {json.dumps(details, ensure_ascii=False)}")

    try:
        # ---------------- PHASE 1: Fresh isolated GUI Blender ----------------
        proc1 = session.launch(out_dir / "blender_phase1.log")
        cu1 = OrcaComputerClient(orca_exe, app=f"pid:{proc1.pid}", allow_foreground=True)
        wait_for_window(cu1, proc1, timeout_s=30.0)

        _dismiss_splash_if_needed(cu1, ocr, out_dir, "s0_p1")

        # Step 1: Real GUI Preferences > Add-ons enablement.
        prefs_info = _enable_addon_via_preferences_ui(cu1, ocr, session, out_dir)
        inst1 = read_instance_file(session.instance_file)
        if not inst1:
            raise RuntimeError("instance.json missing after enabling addon in Preferences")
        token1 = str(inst1.get("token", ""))
        add_step(
            "step1_enable_addon_via_preferences_ui",
            bool(prefs_info["addon_enabled_via_ui"]) and bool(prefs_info["userpref_saved"]),
            prefs_info,
        )

        # Step 2: Open Sidebar (N) & click vertical 'MCP Bridge' tab + Dual Oracle RUNNING check.
        png_s2, scale_s2, snap_s2 = _ensure_mcp_bridge_tab_open(cu1, ocr, out_dir, "s2_running")
        vis_s2 = evaluate_panel_state(snap_s2, "running", expected_port=port, secret_token=token1)
        with McpStdioClient(mcp_bin, session.make_env()) as mcp:
            ok_st, st_payload = mcp.call_tool("blender_session", {"action": "status"})
            ok_rd, rd_payload = mcp.call_tool("scene_read", {})
        proto_s2 = ok_st and ok_rd and st_payload.get("mode") == "gui" and int(st_payload.get("port", 0)) == port
        draw_annotated_overlay(
            png_s2,
            out_dir / "s2_running_annotated.png",
            snap_s2,
            banner=f"S2 Running: visual={vis_s2.passed} proto={proto_s2}",
        )
        add_step(
            "step2_sidebar_tab_and_running_dual_oracle",
            vis_s2.passed and proto_s2,
            {
                "visual": vis_s2.__dict__,
                "mcp_status": st_payload,
                "mcp_scene_read_ok": ok_rd,
                "screenshot": str(png_s2),
            },
        )

        # Step 3: Real mouse click 'Stop MCP Bridge' -> Dual Oracle STOPPED check.
        stop_btn = find_phrase_matches(snap_s2, "Stop MCP Bridge", orientation="horizontal")
        if not stop_btn:
            raise RuntimeError("Stop MCP Bridge button not found on screen for Step 3")
        _click_match(
            cu1,
            stop_btn[0],
            scale_s2,
            png_s2,
            snap_s2,
            out_dir / "s3_click_stop_debug.png",
            out_dir / "s3_after_stop_click.png",
            banner="S3: Click Stop MCP Bridge",
        )
        stopped_tcp = bool(wait_until(lambda: not is_tcp_listening("127.0.0.1", port), timeout_s=5.0, interval_s=0.2))
        time.sleep(0.4)
        png_s3, scale_s3, snap_s3 = _capture_and_scan(cu1, ocr, out_dir / "s3_stopped_verify.png")
        vis_s3 = evaluate_panel_state(snap_s3, "stopped")
        panel_roi_s3 = _derive_panel_roi(snap_s2, scale_s2)
        mae_s2_s3 = compute_png_roi_mae(png_s2, png_s3, roi=panel_roi_s3)
        draw_annotated_overlay(
            png_s3,
            out_dir / "s3_stopped_annotated.png",
            snap_s3,
            banner=f"S3 Stopped: visual={vis_s3.passed} tcp_closed={stopped_tcp} panel_mae={mae_s2_s3}",
        )
        add_step(
            "step3_click_stop_button_dual_oracle",
            vis_s3.passed and stopped_tcp and mae_s2_s3 > 0.0,
            {
                "visual": vis_s3.__dict__,
                "tcp_closed": stopped_tcp,
                "panel_roi": list(panel_roi_s3),
                "panel_roi_mae_vs_running": mae_s2_s3,
                "screenshot": str(png_s3),
            },
        )

        # Step 4: Real mouse click 'Start MCP Bridge' -> Dual Oracle RUNNING + new masked token.
        start_btn = find_phrase_matches(snap_s3, "Start MCP Bridge", orientation="horizontal")
        if not start_btn:
            raise RuntimeError("Start MCP Bridge button not found on screen for Step 4")
        _click_match(
            cu1,
            start_btn[0],
            scale_s3,
            png_s3,
            snap_s3,
            out_dir / "s4_click_start_debug.png",
            out_dir / "s4_after_start_click.png",
            banner="S4: Click Start MCP Bridge",
        )
        restarted_tcp = bool(wait_until(lambda: is_tcp_listening("127.0.0.1", port), timeout_s=5.0, interval_s=0.2))
        time.sleep(0.4)
        inst2 = read_instance_file(session.instance_file) or {}
        token2 = str(inst2.get("token", ""))
        png_s4, _, snap_s4 = _capture_and_scan(cu1, ocr, out_dir / "s4_restarted_verify.png")
        vis_s4 = evaluate_panel_state(snap_s4, "running", expected_port=port, secret_token=token2)
        with McpStdioClient(mcp_bin, session.make_env()) as mcp:
            ok_st4, st4 = mcp.call_tool("blender_session", {"action": "status"})
            ok_rd4, _ = mcp.call_tool("scene_read", {})
        proto_s4 = restarted_tcp and ok_st4 and ok_rd4 and st4.get("mode") == "gui"
        draw_annotated_overlay(
            png_s4,
            out_dir / "s4_restarted_annotated.png",
            snap_s4,
            banner=f"S4 Restarted: visual={vis_s4.passed} proto={proto_s4}",
        )
        add_step(
            "step4_click_start_button_dual_oracle",
            vis_s4.passed and proto_s4 and bool(token2),
            {
                "visual": vis_s4.__dict__,
                "mcp_status": st4,
                "token_rotated": token2 != token1,
                "screenshot": str(png_s4),
            },
        )

        # Step 5: MCP object_create + save_file + scene_manage new_scene survival check.
        probe_blend = session.files_dir / "cu_gui_probe.blend"
        with McpStdioClient(mcp_bin, session.make_env()) as mcp:
            ok_cr, cr_res = mcp.call_tool(
                "object_create",
                {"kind": "MESH", "primitive": "CUBE", "name": "CuGuiProbeCube", "location": [1.5, -1.0, 0.5]},
            )
            ok_sv, sv_res = mcp.call_tool("scene_manage", {"action": "save_file", "filepath": str(probe_blend)})
            ok_ns, ns_res = mcp.call_tool("scene_manage", {"action": "new_scene"})
            ok_rd5, rd5 = mcp.call_tool("scene_read", {})
        names_after_ns = [o.get("name") for o in (rd5.get("objects") or []) if isinstance(o, dict)]
        time.sleep(0.4)
        png_s5, _, snap_s5 = _capture_and_scan(cu1, ocr, out_dir / "s5_after_new_scene.png")
        vis_s5 = evaluate_panel_state(snap_s5, "running", expected_port=port, secret_token=token2)
        proto_s5 = ok_cr and ok_sv and ok_ns and ok_rd5 and ("CuGuiProbeCube" not in names_after_ns)
        draw_annotated_overlay(
            png_s5,
            out_dir / "s5_after_new_scene_annotated.png",
            snap_s5,
            banner=f"S5 new_scene survival: visual={vis_s5.passed} proto={proto_s5}",
        )
        add_step(
            "step5_new_scene_survival_dual_oracle",
            vis_s5.passed and proto_s5,
            {
                "visual": vis_s5.__dict__,
                "object_create_ok": ok_cr,
                "save_file_ok": ok_sv,
                "new_scene_ok": ok_ns,
                "objects_after_new_scene": names_after_ns,
                "screenshot": str(png_s5),
                "raw_results": {"create": cr_res, "save": sv_res, "new_scene": ns_res},
            },
        )

        # Step 6: MCP open_file + real Computer-Use re-selection of MCP Bridge tab if UI switched.
        with McpStdioClient(mcp_bin, session.make_env()) as mcp:
            ok_op, op_res = mcp.call_tool("scene_manage", {"action": "open_file", "filepath": str(probe_blend)})
            ok_rd6, rd6 = mcp.call_tool("scene_read", {})
        names_after_op = [o.get("name") for o in (rd6.get("objects") or []) if isinstance(o, dict)]
        time.sleep(0.4)
        png_s6, _, snap_s6 = _ensure_mcp_bridge_tab_open(cu1, ocr, out_dir, "s6_after_open_file")
        vis_s6 = evaluate_panel_state(snap_s6, "running", expected_port=port, secret_token=token2)
        proto_s6 = ok_op and ok_rd6 and ("CuGuiProbeCube" in names_after_op)
        draw_annotated_overlay(
            png_s6,
            out_dir / "s6_after_open_file_annotated.png",
            snap_s6,
            banner=f"S6 open_file survival: visual={vis_s6.passed} proto={proto_s6}",
        )
        add_step(
            "step6_open_file_and_tab_reselect_dual_oracle",
            vis_s6.passed and proto_s6,
            {
                "visual": vis_s6.__dict__,
                "open_file_ok": ok_op,
                "objects_after_open": names_after_op,
                "open_res": op_res,
                "screenshot": str(png_s6),
            },
        )

        # Step 7: MCP blender_session shutdown -> immediate visual redraw WITHOUT mouse hover!
        png_s7_before, scale_s7_before, snap_s7_before = _capture_and_scan(cu1, ocr, out_dir / "s7_before_shutdown.png")
        with McpStdioClient(mcp_bin, session.make_env()) as mcp:
            ok_sd, sd_res = mcp.call_tool("blender_session", {"action": "shutdown"})
        tcp_down_s7 = bool(wait_until(lambda: not is_tcp_listening("127.0.0.1", port), timeout_s=5.0, interval_s=0.2))
        time.sleep(0.6)
        # Read-only get-app-state: zero mouse move or click -> proves _tag_gui_redraw immediately redrew UI!
        png_s7_after, _, snap_s7_after = _capture_and_scan(cu1, ocr, out_dir / "s7_after_shutdown_no_mouse.png")
        vis_s7 = evaluate_panel_state(snap_s7_after, "stopped")
        panel_roi_s7 = _derive_panel_roi(snap_s7_before, scale_s7_before)
        mae_s7 = compute_png_roi_mae(png_s7_before, png_s7_after, roi=panel_roi_s7)
        draw_annotated_overlay(
            png_s7_after,
            out_dir / "s7_after_shutdown_annotated.png",
            snap_s7_after,
            banner=f"S7 MCP shutdown redraw (no mouse): visual={vis_s7.passed} tcp_down={tcp_down_s7} panel_mae={mae_s7}",
        )
        add_step(
            "step7_mcp_shutdown_immediate_redraw_no_mouse",
            ok_sd and bool(sd_res.get("bridge_acknowledged")) and tcp_down_s7 and vis_s7.passed and mae_s7 > 0.0,
            {
                "visual": vis_s7.__dict__,
                "shutdown_ok": ok_sd,
                "shutdown_res": sd_res,
                "tcp_closed": tcp_down_s7,
                "panel_roi": list(panel_roi_s7),
                "panel_roi_mae_no_mouse": mae_s7,
                "screenshot": str(png_s7_after),
            },
        )

        # Cleanly close Phase 1 Blender before Phase 2 restart test.
        p1_closed = session.stop()
        time.sleep(1.0)

        # ---------------- PHASE 2: Pure vanilla GUI Blender restart persistence ----------------
        if session.instance_file.is_file():
            session.instance_file.unlink(missing_ok=True)
        proc2 = session.launch(out_dir / "blender_phase2.log")
        cu2 = OrcaComputerClient(orca_exe, app=f"pid:{proc2.pid}", allow_foreground=True)
        wait_for_window(cu2, proc2, timeout_s=30.0)
        inst3 = wait_until(lambda: read_instance_file(session.instance_file), timeout_s=15.0, interval_s=0.25)
        token3 = str((inst3 or {}).get("token", ""))
        _dismiss_splash_if_needed(cu2, ocr, out_dir, "s8_p2")
        png_s8, _, snap_s8 = _ensure_mcp_bridge_tab_open(cu2, ocr, out_dir, "s8_restart")
        vis_s8 = evaluate_panel_state(snap_s8, "running", expected_port=port, secret_token=token3)
        with McpStdioClient(mcp_bin, session.make_env()) as mcp:
            ok_st8, st8 = mcp.call_tool("blender_session", {"action": "status"})
            ok_rd8, _ = mcp.call_tool("scene_read", {})
        proto_s8 = bool(inst3) and ok_st8 and ok_rd8 and st8.get("mode") == "gui"
        draw_annotated_overlay(
            png_s8,
            out_dir / "s8_restart_annotated.png",
            snap_s8,
            banner=f"S8 Restart persistence: visual={vis_s8.passed} proto={proto_s8}",
        )
        p2_closed = session.stop()
        add_step(
            "step8_restart_persistence_dual_oracle",
            p1_closed and p2_closed and vis_s8.passed and proto_s8,
            {
                "visual": vis_s8.__dict__,
                "mcp_status": st8,
                "phase1_closed": p1_closed,
                "phase2_closed": p2_closed,
                "userpref_exists": (session.config_dir / "userpref.blend").is_file(),
                "screenshot": str(png_s8),
            },
        )

        report["passed"] = True
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["passed"] = False
    finally:
        session.stop()
        ocr.close()
        report["finished_at"] = iso_now()
        (out_dir / "gui_cu_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        md_lines = [
            "# GUI Computer-Use Verification Report",
            "",
            f"- Result: **{'PASS' if report['passed'] else 'FAIL'}**",
            f"- Started: `{report['started_at']}`",
            f"- Finished: `{report['finished_at']}`",
            f"- Port: `{port}`",
            "",
            "| Step | Result | Screenshot |",
            "| --- | --- | --- |",
        ]
        for st in report["steps"]:
            shot = st["details"].get("screenshot", "")
            md_lines.append(f"| {st['name']} | {'PASS' if st['passed'] else 'FAIL'} | {shot} |")
        if "error" in report:
            md_lines.extend(["", f"Error: `{report['error']}`"])
        (out_dir / "gui_cu_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Visual-Anchor Dual-Oracle GUI Computer-Use Driver")
    parser.add_argument("--doctor", action="store_true", help="check Blender, MCP binary, Orca, and WinRT OCR")
    parser.add_argument("--self-test", action="store_true", help="run offline positive + negative controls")
    parser.add_argument("--image", default="", help="optional real screenshot PNG for --self-test WinRT OCR check")
    parser.add_argument("--execute-gui", action="store_true", help="run full 8-step live GUI Computer-Use journey")
    parser.add_argument(
        "--allow-foreground",
        action="store_true",
        help="required explicit consent flag to allow --restore-window foreground clicks/keys on Windows",
    )
    parser.add_argument("--out-dir", default="", help="output directory for screenshots and reports")
    parser.add_argument("--blender", default=os.environ.get("BLENDER_EXECUTABLE", str(DEFAULT_BLENDER)))
    parser.add_argument("--orca", default=os.environ.get("ORCA_EXECUTABLE", str(DEFAULT_ORCA)))
    parser.add_argument("--mcp-bin", default=str(DEFAULT_MCP_BIN))
    args = parser.parse_args()

    if args.doctor:
        info = run_doctor(Path(args.blender), Path(args.orca), Path(args.mcp_bin))
        print(json.dumps(info, indent=2, ensure_ascii=False))
        return 0 if info["all_ok"] else 1

    if args.self_test:
        sample = Path(args.image) if args.image else None
        ok, results = run_self_test(sample)
        print(json.dumps({"passed": ok, "checks": results}, indent=2, ensure_ascii=False))
        return 0 if ok else 1

    if args.execute_gui:
        out_dir = Path(args.out_dir) if args.out_dir else Path(tempfile.mkdtemp(prefix="blender_mcp_gui_cu_"))
        report = run_gui_journey(
            blender_exe=Path(args.blender),
            orca_exe=Path(args.orca),
            mcp_bin=Path(args.mcp_bin),
            out_dir=out_dir,
            allow_foreground=args.allow_foreground,
        )
        print(json.dumps({"passed": report["passed"], "out_dir": str(out_dir), "error": report.get("error")}, indent=2))
        return 0 if report["passed"] else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
