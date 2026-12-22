from contextlib import contextmanager
from dataclasses import dataclass
import errno
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

import bpy
from bpy_extras import anim_utils
import aud
import numpy as np

from . import platform_compat
from .errors import BridgeError
from .security import sanitize_name, validate_safe_blend_path, validate_safe_path

from .common import _KeyInsertLog, _finite_number, _opt_bool, _opt_int


VSE_EDIT_MARKER = "_vse_edit_scene"

VSE_MANAGED_KEYS = "_vse_managed_keys"

VSE_CUSTOM_STATE_KEYS = (VSE_MANAGED_KEYS,)

VSE_GRADE_STRIP = "_vse_grade"

VSE_FONT_TOKENS = platform_compat.VSE_FONT_TOKENS

VSE_ENCODERS = platform_compat.VSE_ENCODERS

VSE_HARDWARE_ENCODERS = platform_compat.VSE_HARDWARE_ENCODERS

VSE_ENCODER_VENDORS = {
    "h264_nvenc": "NVIDIA",
    "h264_videotoolbox": "Apple",
    "h264_vaapi": "VAAPI",
    "h264_amf": "AMD",
    "h264_qsv": "Intel",
    "libx264": "x264",
}

_X264_PRESETS = {
    "p1": "ultrafast",
    "p2": "superfast",
    "p3": "veryfast",
    "p4": "faster",
    "p5": "fast",
    "p6": "medium",
    "p7": "slow",
}


def _vse_videotoolbox_quality(cq: int) -> int:
    return max(1, min(100, round((51 - cq) * 100 / 51)))


def _vse_nvenc_args(preset: str, cq: int) -> list[str]:
    return [
        "-c:v",
        "h264_nvenc",
        "-preset",
        preset,
        "-tune",
        "hq",
        "-rc",
        "vbr",
        "-cq",
        str(cq),
        "-b:v",
        "0",
    ]


def _vse_videotoolbox_args(preset: str, cq: int) -> list[str]:
    return [
        "-c:v",
        "h264_videotoolbox",
        "-q:v",
        str(_vse_videotoolbox_quality(cq)),
    ]


def _vse_vaapi_args(preset: str, cq: int) -> list[str]:
    return [
        "-vf",
        "format=nv12,hwupload",
        "-c:v",
        "h264_vaapi",
        "-qp",
        str(cq),
    ]


def _vse_amf_args(preset: str, cq: int) -> list[str]:
    return [
        "-c:v",
        "h264_amf",
        "-rc",
        "cqp",
        "-qp_i",
        str(cq),
        "-qp_p",
        str(cq),
    ]


def _vse_qsv_args(preset: str, cq: int) -> list[str]:
    return ["-c:v", "h264_qsv", "-global_quality", str(max(1, int(cq)))]


def _vse_libx264_args(preset: str, cq: int) -> list[str]:
    return [
        "-c:v",
        "libx264",
        "-preset",
        _X264_PRESETS.get(preset, "fast"),
        "-crf",
        str(cq),
    ]


@dataclass(frozen=True)
class VseEncoderSpec:
    name: str
    hardware: bool
    build_args: Callable[[str, int], list[str]]
    pixel_format: str | None = "yuv420p"


def _vse_vaapi_device(dri_dir: Path = Path("/dev/dri"), environ=None) -> str:
    env = os.environ if environ is None else environ
    override = str(env.get("BLENDER_MCP_VAAPI_DEVICE") or "").strip()
    if override:
        return override
    try:
        nodes = sorted(
            node for node in Path(dri_dir).iterdir() if node.name.startswith("renderD")
        )
    except OSError:
        nodes = []
    if nodes:
        return str(nodes[0])
    return "/dev/dri/renderD128"


def _vse_pre_input_args(encoder: str) -> tuple[str, ...]:
    if encoder == "h264_vaapi":
        return ("-vaapi_device", _vse_vaapi_device())
    return ()


VSE_ENCODER_SPECS = {
    "h264_nvenc": VseEncoderSpec("h264_nvenc", True, _vse_nvenc_args),
    "h264_videotoolbox": VseEncoderSpec(
        "h264_videotoolbox", True, _vse_videotoolbox_args
    ),
    "h264_vaapi": VseEncoderSpec(
        "h264_vaapi",
        True,
        _vse_vaapi_args,
        pixel_format=None,
    ),
    "h264_amf": VseEncoderSpec("h264_amf", True, _vse_amf_args),
    "h264_qsv": VseEncoderSpec("h264_qsv", True, _vse_qsv_args, pixel_format="nv12"),
    "libx264": VseEncoderSpec("libx264", False, _vse_libx264_args),
}

VSE_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".exr", ".tif", ".tiff", ".bmp", ".webp"}

VSE_MOVIE_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}

VSE_SOUND_EXTS = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".aif", ".aiff"}

VSE_FONT_EXTS = {".ttf", ".ttc", ".otf"}

VSE_MAX_STRIP_NAME_BYTES = 61

VSE_FRAME_MAX = 1_048_574


VSE_STRIP_PROPS = (
    "name",
    "channel",
    "frame_start",
    "frame_offset_start",
    "frame_offset_end",
    "blend_type",
    "blend_alpha",
    "color_multiply",
    "color_saturation",
    "mute",
    "volume",
    "pan",
    "text",
    "font",
    "font_size",
    "location",
    "anchor_x",
    "anchor_y",
    "wrap_width",
    "use_shadow",
    "shadow_offset",
    "use_outline",
    "outline_width",
    "use_box",
    "box_margin",
    "box_roundness",
    "space_line",
    "use_bold",
    "use_italic",
    "color",
    "box_color",
    "outline_color",
    "shadow_color",
)

def _vse_fps(scene) -> float:
    base = float(getattr(scene.render, "fps_base", 1.0) or 1.0)
    return float(scene.render.fps) / base

def _vse_effective_res(scene) -> tuple[int, int]:
    pct = max(1, int(scene.render.resolution_percentage)) / 100.0
    return (
        max(1, int(round(scene.render.resolution_x * pct))),
        max(1, int(round(scene.render.resolution_y * pct))),
    )

def _vse_scene(params: dict, require_marked: bool = True):
    if "scene_name" in params:
        raw_name = params["scene_name"]
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise BridgeError("INVALID_PARAMS", "'scene_name' must be a non-empty string")
        name = raw_name
    else:
        name = bpy.context.scene.name
    scene = bpy.data.scenes.get(name)
    if scene is None:
        raise BridgeError("NOT_FOUND", f"Scene '{name}' does not exist")
    if require_marked and not scene.get(VSE_EDIT_MARKER) and not _opt_bool(params, "allow_foreign_scene", False):
        raise BridgeError(
            "CONFLICT",
            f"Scene '{name}' is not a VSE edit scene; call vse_edit setup first "
            f"or pass allow_foreign_scene=true",
        )
    return scene

def _vse_se(scene, create: bool = True):
    se = scene.sequence_editor
    if se is None and create:
        se = scene.sequence_editor_create()
    return se

def _vse_strips(scene):
    se = _vse_se(scene)
    return se, (se.strips if se is not None else None)

def _vse_find_strip(scene, name: str):
    se, strips = _vse_strips(scene)
    if strips is None:
        raise BridgeError("NOT_FOUND", f"Scene '{scene.name}' has no sequence editor")
    strip = strips.get(name)
    if strip is None:
        raise BridgeError("NOT_FOUND", f"Strip '{name}' does not exist in scene '{scene.name}'")
    return strip

def _vse_span(strip) -> tuple[int, int]:
    return int(strip.frame_final_start), int(strip.frame_final_end)

def _vse_overlaps(a0: int, a1: int, b0: int, b1: int) -> bool:
    return a0 < b1 and b0 < a1

def _vse_validate_strip_name(name: str, field: str = "name") -> str:
    if not isinstance(name, str) or not name:
        raise BridgeError("INVALID_PARAMS", f"'{field}' must be a non-empty string")
    if len(name.encode("utf-8")) > VSE_MAX_STRIP_NAME_BYTES:
        raise BridgeError(
            "INVALID_PARAMS",
            f"'{field}' exceeds Blender's {VSE_MAX_STRIP_NAME_BYTES}-byte strip name limit",
        )
    return name

def _vse_effect_rank(strip) -> int:
    try:
        if int(getattr(strip, "input_count", 0) or 0) > 0:
            return 0
        if getattr(strip, "input_1", None) is not None or getattr(strip, "input_2", None) is not None:
            return 0
    except (AttributeError, ReferenceError, RuntimeError):
        pass
    return 1

def _vse_remove_strips(se, strips) -> list[str]:
    removed = []
    for strip in sorted(strips, key=_vse_effect_rank):
        try:
            name = strip.name
        except ReferenceError:
            continue
        current = se.strips.get(name)
        if current is None:
            continue
        se.strips.remove(current)
        removed.append(name)
    return removed

def _vse_validate_dependent_effects(scene, se) -> None:
    _se, strips = _vse_strips(scene)
    if strips is None:
        return
    for effect in list(strips):
        try:
            etype = effect.type
            in1 = getattr(effect, "input_1", None)
            in2 = getattr(effect, "input_2", None)
        except (AttributeError, ReferenceError, RuntimeError):
            continue
        if etype not in ("CROSS", "GAMMA_CROSS") and int(getattr(effect, "input_count", 0) or 0) < 2:
            continue
        if in1 is None or in2 is None:
            continue
        s1, e1 = _vse_span(in1)
        s2, e2 = _vse_span(in2)
        ov_start, ov_end = max(s1, s2), min(e1, e2)
        if ov_end <= ov_start:
            raise BridgeError(
                "CONFLICT",
                f"Moving strips breaks transition '{effect.name}': inputs '{in1.name}' "
                f"({s1}..{e1 - 1}) and '{in2.name}' ({s2}..{e2 - 1}) no longer overlap",
            )
        es, ee = _vse_span(effect)
        check_start, check_end = min(es, ov_start), max(ee, ov_end)
        for other in strips:
            if other.name == effect.name or int(other.channel) != int(effect.channel):
                continue
            o0, o1 = _vse_span(other)
            if _vse_overlaps(check_start, check_end, o0, o1):
                raise BridgeError(
                    "CONFLICT",
                    f"Transition '{effect.name}' on channel {int(effect.channel)} would "
                    f"overlap '{other.name}' on frames {o0}..{o1 - 1}",
                )

def _vse_check_channel(scene, channel: int, start: int, end: int, exclude=()):
    _se, strips = _vse_strips(scene)
    if strips is None:
        return
    for other in strips:
        if other.channel != channel or other.name in exclude:
            continue
        b0, b1 = _vse_span(other)
        if _vse_overlaps(start, end, b0, b1):
            raise BridgeError(
                "CONFLICT",
                f"Channel {channel} already has strip '{other.name}' on frames {b0}..{b1 - 1}; "
                f"new strip would occupy {start}..{end - 1}",
            )

def _vse_temp_channel(scene, exclude_names=(), avoid=()) -> int:
    _se, strips = _vse_strips(scene)
    used = {int(s.channel) for s in strips if s.name not in exclude_names} if strips is not None else set()
    used.update(int(c) for c in avoid)
    for candidate in range(127, 0, -1):
        if candidate not in used:
            return candidate
    raise BridgeError("EXECUTION_ERROR", "No free VSE channel is available for a temporary move")

def _vse_park_strip(scene, strip, avoid=()) -> None:
    current = int(strip.channel)
    temp = _vse_temp_channel(
        scene, exclude_names={strip.name}, avoid={current, *[int(c) for c in avoid]}
    )
    strip.channel = temp
    if int(strip.channel) != temp:
        raise BridgeError(
            "CONFLICT",
            f"Strip '{strip.name}' could not be parked on channel {temp} "
            f"(Blender moved it to {int(strip.channel)})",
        )

def _vse_move_strip(scene, strip, channel: int, start: int) -> None:
    channel = int(channel)
    start = int(start)
    if int(strip.channel) != channel:
        _vse_park_strip(scene, strip)
    _vse_place(strip, start)
    if int(strip.channel) != channel:
        strip.channel = channel
        if int(strip.channel) != channel:
            raise BridgeError(
                "CONFLICT",
                f"Channel {channel} is occupied; Blender moved strip '{strip.name}' "
                f"to channel {int(strip.channel)}",
            )
    if int(strip.frame_final_start) != start:
        raise BridgeError(
            "EXECUTION_ERROR",
            f"Strip '{strip.name}' ended at frame {int(strip.frame_final_start)} instead of {start}",
        )

def _vse_next_start(scene, se) -> int:
    end = int(scene.frame_start)
    if se is not None:
        for strip in se.strips:
            end = max(end, int(strip.frame_final_end))
    return end

def _vse_extend_frame_end(scene, last_frame: int) -> None:
    if int(scene.frame_end) < int(last_frame):
        scene.frame_end = int(last_frame)

def _vse_movie_rate(strip, scene) -> float:
    if getattr(strip, "type", "") != "MOVIE" or not strip.get("_vse_auto_rate"):
        return 1.0
    keys = getattr(strip, "retiming_keys", None)
    if keys is not None and len(keys) > 0:
        return 1.0
    source_fps = float(strip.get("_vse_source_fps") or getattr(strip, "fps", 0.0) or 0.0)
    scene_fps = _vse_fps(scene)
    if source_fps <= 0.0 or scene_fps <= 0.0:
        return 1.0
    return source_fps / scene_fps

def _vse_source_total(strip, scene=None) -> int:
    total = int(strip.duration) + int(strip.frame_offset_start) + int(strip.frame_offset_end)
    rate = _vse_movie_rate(strip, scene) if scene is not None else 1.0
    if rate != 1.0:
        return int(round(total * rate))
    return total

def _vse_apply_source_trim(
    strip, source_start=None, source_end=None, duration=None, scene=None
) -> dict:
    # Single-frame IMAGE strips can be held for any positive duration on the timeline
    # without being bounded by their 1-frame source element count.
    if (
        strip.type == "IMAGE"
        and len(getattr(strip, "elements", ())) == 1
        and source_start is None
        and source_end is None
    ):
        desired = int(duration) if duration is not None else max(1, int(strip.frame_final_duration))
        if desired < 1:
            raise BridgeError("INVALID_PARAMS", "duration_frames must be >= 1")
        strip.frame_offset_start = 0.0
        strip.frame_offset_end = 0.0
        strip.frame_final_duration = int(desired)
        if int(strip.frame_final_duration) != desired:
            raise BridgeError(
                "EXECUTION_ERROR",
                f"Blender kept {strip.frame_final_duration} frames instead of {desired}",
            )
        return {
            "source_total": 1,
            "source_start": 0,
            "source_end": 1,
            "duration": desired,
            "still_hold": True,
        }
    rate = _vse_movie_rate(strip, scene) if scene is not None else 1.0
    total = _vse_source_total(strip, scene)
    start = int(source_start) if source_start is not None else int(strip.frame_offset_start)
    end = int(source_end) if source_end is not None else total - int(strip.frame_offset_end)
    if duration is not None:
        duration = int(duration)
        if duration < 1:
            raise BridgeError("INVALID_PARAMS", "duration_frames must be >= 1")
        end = start + duration
    if start < 0 or end < 1 or end > total or end <= start:
        raise BridgeError(
            "INVALID_PARAMS",
            f"Invalid source range {start}..{end} for a {total}-frame source",
        )
    timeline_total = int(round(total / rate))
    timeline_start = int(round(start / rate))
    timeline_end = int(round(end / rate))
    if timeline_end <= timeline_start:
        raise BridgeError(
            "INVALID_PARAMS",
            f"Source range {start}..{end} is shorter than one timeline frame at {rate:.6g}x",
        )
    desired = timeline_end - timeline_start
    strip.frame_offset_start = float(timeline_start)
    strip.frame_offset_end = float(timeline_total - timeline_end)
    if int(strip.frame_final_duration) != desired:
        strip.frame_final_duration = int(desired)
    if int(strip.frame_final_duration) != desired:
        raise BridgeError(
            "EXECUTION_ERROR",
            f"Blender kept {strip.frame_final_duration} frames instead of {desired}",
        )
    result = {
        "source_total": total,
        "source_start": start,
        "source_end": end,
        "duration": end - start,
    }
    if rate != 1.0:
        result["timeline_duration"] = desired
        result["rate"] = round(float(rate), 9)
    return result

@contextmanager
def _vse_sequencer_context(scene):
    wm = bpy.context.window_manager
    window = area = None
    changed = False
    if wm is not None:
        for candidate in wm.windows:
            for candidate_area in candidate.screen.areas:
                if candidate_area.type == "SEQUENCE_EDITOR":
                    window, area = candidate, candidate_area
                    break
            if area is not None:
                break
        if area is None:
            for candidate in wm.windows:
                for candidate_area in candidate.screen.areas:
                    if candidate_area.type == "VIEW_3D":
                        window, area = candidate, candidate_area
                        changed = True
                        break
                if area is not None:
                    break
        if area is None:
            for candidate in wm.windows:
                if candidate.screen.areas:
                    window, area = candidate, candidate.screen.areas[0]
                    changed = True
                    break
    if window is None or area is None:
        yield False
        return
    previous_type = area.type
    previous_scene = window.scene
    try:
        if changed:
            area.type = "SEQUENCE_EDITOR"
        with bpy.context.temp_override(
            scene=scene,
            sequencer_scene=scene,
            window=window,
            screen=window.screen,
            area=area,
        ):
            yield True
    finally:
        if changed:
            area.type = previous_type
        try:
            window.scene = previous_scene
        except Exception:
            pass

def _vse_new_movie(scene, se, name: str, path: Path, channel: int, start: int):
    strip = se.strips.new_movie(name=name, filepath=str(path), channel=channel, frame_start=start)
    source_fps = float(getattr(strip, "fps", 0.0) or 0.0)
    scene_fps = _vse_fps(scene)
    if source_fps <= 0.0 or abs(source_fps - scene_fps) <= 1e-4:
        return strip

    # Raw new_movie() maps one source frame to one timeline frame, which makes a
    # 24 fps clip play at half speed on a 12 fps timeline.  Re-import through the
    # operator so Blender sets SEQ_AUTO_PLAYBACK_RATE (the flag has no RNA setter).
    se.strips.remove(strip)
    before = {other.name for other in se.strips}
    previous_fps = int(scene.render.fps)
    previous_fps_base = float(scene.render.fps_base)
    try:
        with _vse_sequencer_context(scene) as available:
            if not available:
                raise BridgeError(
                    "EXECUTION_ERROR",
                    "Cannot retime movie media: no sequencer area is available for "
                    "Blender's movie_strip_add operator",
                )
            try:
                bpy.ops.sequencer.movie_strip_add(
                    filepath=str(path),
                    frame_start=int(start),
                    channel=int(channel),
                    adjust_playback_rate=True,
                    use_framerate=False,
                    sound=False,
                    set_view_transform=False,
                    fit_method="FIT",
                )
            except Exception as exc:
                raise BridgeError(
                    "EXECUTION_ERROR",
                    f"Retimed movie import failed for '{path.name}': {exc}",
                )
        created = [other for other in se.strips if other.name not in before]
        if len(created) != 1:
            raise BridgeError(
                "EXECUTION_ERROR",
                f"Retimed movie import created {len(created)} strips instead of 1",
            )
        strip = created[0]
        strip.name = name
        strip["_vse_auto_rate"] = True
        strip["_vse_source_fps"] = source_fps
        return strip
    except Exception:
        for extra in [other for other in se.strips if other.name not in before]:
            try:
                se.strips.remove(extra)
            except Exception:
                pass
        raise
    finally:
        scene.render.fps = previous_fps
        scene.render.fps_base = previous_fps_base

def _vse_place(strip, final_start: int) -> None:
    if int(strip.frame_final_start) == int(final_start):
        return
    channel = int(strip.channel)
    delta = int(final_start) - int(strip.frame_final_start)
    strip.frame_start = float(strip.frame_start + delta)
    # Blender moves the strip's f-curve keys with frame_start; keep the
    # bridge-managed key metadata in sync so a later fade update still
    # recognises its own keys (review F-02/F-03 with timeline_start moves).
    _vse_shift_managed_meta(strip, delta)
    if int(strip.channel) != channel:
        raise BridgeError(
            "CONFLICT",
            f"Moving strip '{strip.name}' to frame {final_start} made Blender move it from "
            f"channel {channel} to channel {int(strip.channel)} because the target channel "
            f"is occupied",
        )
    if int(strip.frame_final_start) != int(final_start):
        raise BridgeError(
            "EXECUTION_ERROR",
            f"Strip '{strip.name}' could not be placed at frame {final_start}",
        )

def _vse_source_size(strip):
    try:
        element = strip.elements[0]
        width, height = int(element.orig_width), int(element.orig_height)
        if width > 0 and height > 0:
            return width, height
    except (AttributeError, IndexError, TypeError):
        pass
    return None

def _vse_apply_fit(strip, scene, fit: str) -> dict:
    size = _vse_source_size(strip)
    if size is None:
        return {"fit": fit, "applied": False, "reason": "unknown source size"}
    src_w, src_h = size
    res_w, res_h = _vse_effective_res(scene)
    if fit == "NONE":
        scale_x = scale_y = 1.0
    elif fit == "STRETCH":
        scale_x, scale_y = res_w / src_w, res_h / src_h
    elif fit == "CROP":
        scale = max(res_w / src_w, res_h / src_h)
        scale_x = scale_y = scale
    else:
        scale = min(res_w / src_w, res_h / src_h)
        scale_x = scale_y = scale
    strip.transform.scale_x = float(scale_x)
    strip.transform.scale_y = float(scale_y)
    return {
        "fit": fit,
        "applied": True,
        "source_size": [src_w, src_h],
        "scene_size": [res_w, res_h],
        "scale": [float(scale_x), float(scale_y)],
    }

def _vse_apply_transform(strip, item: dict) -> dict:
    t = strip.transform
    applied = {}
    for key, attr in (
        ("scale_x", "scale_x"),
        ("scale_y", "scale_y"),
        ("offset_x", "offset_x"),
        ("offset_y", "offset_y"),
    ):
        if key in item:
            value = _finite_number(item[key], key)
            setattr(t, attr, value)
            applied[attr] = value
    if "rotation_deg" in item:
        value = _finite_number(item["rotation_deg"], "rotation_deg")
        t.rotation = math.radians(value)
        applied["rotation_deg"] = value
    return applied

def _vse_strip_keys(scene, strip) -> dict:
    try:
        ad = scene.animation_data
        if ad is None or ad.action is None:
            return {}
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
        if cb is None:
            return {}
        prefix = strip.path_from_id("blend_alpha").rsplit(".", 1)[0]
        out = {}
        for fc in cb.fcurves:
            if not (fc.data_path == prefix or fc.data_path.startswith(prefix + ".")):
                continue
            prop = fc.data_path.rsplit(".", 1)[-1]
            out.setdefault(prop, []).append(
                {
                    "index": int(fc.array_index),
                    "keys": [[round(float(k.co[0]), 3), round(float(k.co[1]), 4)] for k in fc.keyframe_points],
                }
            )
        return out
    except Exception:
        return {}

def _vse_strip_info(strip, scene) -> dict:
    start, end = _vse_span(strip)
    info = {
        "name": strip.name, "type": strip.type, "channel": int(strip.channel),
        "frame_start": start, "frame_end": end - 1, "frame_end_exclusive": end,
        "duration": int(strip.frame_final_duration), "mute": bool(strip.mute),
        "blend_type": str(getattr(strip, "blend_type", "")), "blend_alpha": float(getattr(strip, "blend_alpha", 1.0)),
        "blend_alpha_keyed": bool(_vse_curve_keys(scene, strip, "blend_alpha")),
        "color_multiply": float(getattr(strip, "color_multiply", 1.0)),
        "color_saturation": float(getattr(strip, "color_saturation", 1.0)),
        "keyframes": _vse_strip_keys(scene, strip),
    }
    if hasattr(strip, "transform"):
        t = strip.transform
        info["transform"] = {"scale": [float(t.scale_x), float(t.scale_y)], "offset": [float(t.offset_x), float(t.offset_y)], "rotation_deg": round(math.degrees(float(t.rotation)), 4)}
    if strip.type == "MOVIE":
        info.update({"source_fps": float(getattr(strip, "fps", 0.0) or 0.0), "auto_playback_rate": bool(strip.get("_vse_auto_rate")), "source_duration_frames": _vse_source_total(strip, scene)})
    filepath = getattr(strip, "filepath", "")
    if strip.type == "SOUND" and getattr(strip, "sound", None) is not None:
        filepath = str(strip.sound.filepath)
    if filepath:
        resolved = bpy.path.abspath(filepath)
        info.update({"filepath": filepath, "resolved_path": resolved, "media_exists": Path(resolved).exists()})
    if strip.type == "IMAGE":
        directory = getattr(strip, "directory", "")
        resolved_dir = Path(bpy.path.abspath(directory)) if directory else None
        info.update({"directory": directory, "resolved_directory": str(resolved_dir) if resolved_dir else None, "elements": [str(e.filename) for e in strip.elements], "element_count": len(strip.elements), "media_exists": bool(resolved_dir is not None and all((resolved_dir / str(e.filename)).exists() for e in strip.elements))})
    if strip.type == "SOUND":
        info.update({"volume": float(strip.volume), "volume_base": _vse_volume_base(scene, strip), "volume_keyed": bool(_vse_curve_keys(scene, strip, "volume")), "pan": float(strip.pan), "source_channels": _vse_sound_channels(strip.sound), "pan_applied": True})
    if strip.type == "TEXT":
        info.update({"text": str(strip.text), "font": strip.font.filepath if strip.font else None, "font_packed": bool(strip.font and strip.font.packed_file is not None), "font_size": float(strip.font_size), "location": [float(strip.location[0]), float(strip.location[1])], "anchor": [str(strip.anchor_x), str(strip.anchor_y)], "use_box": bool(strip.use_box), "box_color": [round(float(v), 4) for v in strip.box_color], "color": [round(float(v), 4) for v in strip.color]})
    if strip.type in ("MOVIE", "IMAGE", "COLOR", "CROSS"):
        info["source_size"] = _vse_source_size(strip)
    return info

def _vse_scene_info(scene) -> dict:
    se, img, vs = scene.sequence_editor, scene.render.image_settings, scene.view_settings
    return {
        "name": scene.name, "marked": bool(scene.get(VSE_EDIT_MARKER)), "fps": float(scene.render.fps),
        "fps_base": float(scene.render.fps_base), "effective_fps": _vse_fps(scene),
        "resolution": [int(scene.render.resolution_x), int(scene.render.resolution_y)],
        "resolution_percentage": int(scene.render.resolution_percentage), "effective_resolution": list(_vse_effective_res(scene)),
        "frame_start": int(scene.frame_start), "frame_end": int(scene.frame_end), "frame_current": int(scene.frame_current),
        "render_engine": scene.render.engine, "use_sequencer": bool(scene.render.use_sequencer),
        "use_compositing": bool(scene.render.use_compositing), "view_transform": vs.view_transform, "look": vs.look,
        "image_settings": {"media_type": img.media_type, "file_format": img.file_format, "color_mode": img.color_mode, "color_depth": img.color_depth},
        "has_sequence_editor": se is not None,
    }

def _vse_gpu_info() -> dict:
    out = {"cycles_addon": False, "compute_device_type": None, "devices": []}
    try:
        addon = bpy.context.preferences.addons.get("cycles")
        if addon is None:
            return out
        out["cycles_addon"] = True
        prefs = addon.preferences
        out["compute_device_type"] = str(getattr(prefs, "compute_device_type", ""))
        try:
            prefs.get_devices()
        except Exception:
            pass
        out["devices"] = [
            {"name": d.name, "type": d.type, "use": bool(d.use)} for d in prefs.devices
        ]
    except Exception as exc:  # pragma: no cover - driver dependent
        out["error"] = str(exc)
    return out

def _vse_render_state(scene) -> dict:
    img, vs = scene.render.image_settings, scene.view_settings
    return {
        "fps": int(scene.render.fps), "fps_base": float(scene.render.fps_base), "resolution_x": int(scene.render.resolution_x),
        "resolution_y": int(scene.render.resolution_y), "resolution_percentage": int(scene.render.resolution_percentage),
        "frame_start": int(scene.frame_start), "frame_end": int(scene.frame_end), "frame_current": int(scene.frame_current),
        "use_sequencer": bool(scene.render.use_sequencer), "use_compositing": bool(scene.render.use_compositing),
        "use_stamp": bool(scene.render.use_stamp), "film_transparent": bool(scene.render.film_transparent),
        "filepath": str(scene.render.filepath), "engine": str(scene.render.engine), "media_type": str(img.media_type),
        "file_format": str(img.file_format), "color_mode": str(img.color_mode), "color_depth": str(img.color_depth),
        "view_transform": str(vs.view_transform), "look": str(vs.look), "exposure": float(vs.exposure),
        "gamma": float(vs.gamma), "compression": int(getattr(img, "compression", 0) or 0),
    }

def _vse_restore_render_state(scene, state: dict) -> None:
    if not state:
        return
    img, vs, r = scene.render.image_settings, scene.view_settings, scene.render
    try:
        for attr, key in (("fps", "fps"), ("fps_base", "fps_base"), ("resolution_x", "resolution_x"), ("resolution_y", "resolution_y"), ("resolution_percentage", "resolution_percentage")):
            setattr(r, attr, int(state[key]) if key != "fps_base" else float(state[key]))
        scene.frame_start, scene.frame_end = int(state["frame_start"]), int(state["frame_end"])
        for attr in ("media_type", "file_format", "color_mode", "color_depth"):
            setattr(img, attr, state[attr])
        img.compression = int(state.get("compression", 15))
        for attr in ("view_transform", "look"):
            setattr(vs, attr, state[attr])
        vs.exposure, vs.gamma = float(state["exposure"]), float(state["gamma"])
        for attr in ("use_sequencer", "use_compositing", "use_stamp", "film_transparent"):
            setattr(r, attr, bool(state[attr]))
        r.filepath, r.engine = state["filepath"], state["engine"]
        scene.frame_set(int(state["frame_current"]))
    except Exception:
        pass

def _vse_snapshot_value(value):
    if isinstance(value, bpy.types.ID):
        return value
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return tuple(value)
    try:
        return tuple(float(component) for component in value)
    except (TypeError, ValueError):
        return value

def _vse_strip_state(strip) -> dict:
    state = {}
    for name in VSE_STRIP_PROPS:
        if hasattr(strip, name):
            try:
                state[name] = _vse_snapshot_value(getattr(strip, name))
            except (ReferenceError, RuntimeError):
                continue
    try:
        t = strip.transform
        state["__transform__"] = {"scale_x": float(t.scale_x), "scale_y": float(t.scale_y), "offset_x": float(t.offset_x), "offset_y": float(t.offset_y), "rotation": float(t.rotation)}
    except Exception:
        pass
    custom = {}
    for name in VSE_CUSTOM_STATE_KEYS:
        try:
            if name in strip:
                custom[name] = strip[name]
        except (TypeError, AttributeError):
            pass
    if custom:
        state["__custom__"] = custom
    return state

def _vse_restore_strip(strip, state: dict, scene=None) -> None:
    channel = state.get("channel")
    if scene is not None and channel is not None and int(strip.channel) != int(channel):
        try:
            _vse_park_strip(scene, strip)
        except (BridgeError, ReferenceError, RuntimeError):
            pass
    custom = state.get("__custom__", {})
    for name in VSE_CUSTOM_STATE_KEYS:
        if name not in custom:
            try:
                del strip[name]
            except (KeyError, TypeError, AttributeError):
                pass
    for name, value in state.items():
        if name in ("channel", "__custom__"):
            continue
        if name == "__transform__":
            try:
                for key, val in value.items():
                    setattr(strip.transform, key, val)
            except Exception:
                pass
            continue
        try:
            setattr(strip, name, value)
        except (AttributeError, TypeError, RuntimeError, ReferenceError):
            pass
    for name, value in custom.items():
        try:
            strip[name] = value
        except (TypeError, AttributeError):
            pass
    if channel is not None:
        try:
            strip.channel = int(channel)
        except (AttributeError, TypeError, RuntimeError, ReferenceError):
            pass

class _VseTransaction:
    def __init__(self, scene, se_created=False):
        self.scene = scene
        self.se_created = bool(se_created)
        self.se = _vse_se(scene)
        self.before = [(s, _vse_strip_state(s)) for s in list(self.se.strips)]
        self.created = []
        self.keys = _KeyInsertLog(scene)
        self.render_state = _vse_render_state(scene)
        self.frame_current = int(scene.frame_current)
        self.fonts_before = {f.as_pointer() for f in bpy.data.fonts}
        self.sounds_before = {s.as_pointer() for s in bpy.data.sounds}

    def mark_created(self, strip):
        self.created.append(strip)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.rollback()
        return False

    def rollback(self):
        try:
            self.keys.rollback()
        except Exception:
            pass
        for strip in reversed(self.created):
            try:
                if strip.name in self.se.strips:
                    self.se.strips.remove(strip)
            except (ReferenceError, RuntimeError):
                pass
        for strip, state in self.before:
            try:
                _vse_restore_strip(strip, state, self.scene)
            except (ReferenceError, RuntimeError):
                pass
        _vse_restore_render_state(self.scene, self.render_state)
        try:
            self.scene.frame_set(self.frame_current)
        except Exception:
            pass
        for font in list(bpy.data.fonts):
            if font.as_pointer() not in self.fonts_before and font.users == 0:
                try:
                    bpy.data.fonts.remove(font)
                except (RuntimeError, ReferenceError):
                    pass
        for sound in list(bpy.data.sounds):
            if sound.as_pointer() not in self.sounds_before and sound.users == 0:
                try:
                    bpy.data.sounds.remove(sound)
                except (RuntimeError, ReferenceError):
                    pass
        if self.se_created and self.se is not None and len(self.se.strips) == 0:
            try:
                self.scene.sequence_editor_clear()
            except (AttributeError, RuntimeError):
                pass

def _vse_resolve_window():
    win = getattr(bpy.context, "window", None)
    if win is not None:
        return win
    wm = getattr(bpy.context, "window_manager", None)
    if wm is not None and getattr(wm, "windows", None):
        return wm.windows[0]
    for candidate_wm in getattr(bpy.data, "window_managers", ()):
        if getattr(candidate_wm, "windows", None):
            return candidate_wm.windows[0]
    return None


def _vse_activate(scene):
    win = _vse_resolve_window()
    if win is None:
        if bpy.context.scene is scene:
            return None
        raise BridgeError("UNSUPPORTED", "Cannot activate a scene without a window in this context")
    previous = win.scene
    win.scene = scene
    return (win, previous)

def _vse_restore_active(saved) -> None:
    if saved is None:
        return
    try:
        win, previous = saved
        if win is not None and previous is not None:
            win.scene = previous
    except Exception:
        pass

def _vse_font(raw: str):
    if not isinstance(raw, str):
        raise BridgeError("INVALID_PARAMS", "'font' must be a string")
    stripped = raw.strip()
    if not stripped:
        raise BridgeError("INVALID_PARAMS", "'font' must be a non-empty string")
    token = platform_compat.ascii_lower(stripped)
    if token in VSE_FONT_TOKENS:
        path = platform_compat.resolve_vse_font_path(token)
        if path is None:
            if token == "default":
                return None
            raise BridgeError("NOT_FOUND", f"System font for '{token}' was not found")
    else:
        path = validate_safe_path(raw)
    if platform_compat.ascii_lower(path.suffix) not in VSE_FONT_EXTS:
        raise BridgeError("INVALID_PARAMS", f"Unsupported font extension: {path.suffix}")
    if not path.exists():
        raise BridgeError("NOT_FOUND", f"Font file does not exist: {path}")
    try:
        font = bpy.data.fonts.load(str(path), check_existing=True)
    except Exception as exc:
        raise BridgeError("INVALID_PARAMS", f"Font '{path}' could not be loaded: {exc}")
    if font.packed_file is None:
        try:
            font.pack()
        except Exception as exc:
            raise BridgeError("INVALID_PARAMS", f"Font '{path}' could not be packed: {exc}")
    return font

def _vse_validate_text(text: str) -> None:
    if not text or not text.strip():
        raise BridgeError("INVALID_PARAMS", "Subtitle text must not be empty")
    if len(text.encode("utf-8")) > 1000:
        raise BridgeError("INVALID_PARAMS", "Subtitle text exceeds 1000 UTF-8 bytes")
    if any(ord(ch) < 32 and ch != "\n" for ch in text):
        raise BridgeError("INVALID_PARAMS", "Subtitle text must not contain control characters")
    lines = text.split("\n")
    if len(lines) > 5:
        raise BridgeError("INVALID_PARAMS", "Subtitle text may have at most 5 lines")
    for line in lines:
        if len(line.encode("utf-8")) > 200:
            raise BridgeError("INVALID_PARAMS", "Subtitle line exceeds 200 UTF-8 bytes")

def _vse_managed_meta(strip) -> dict:
    try:
        raw = strip.get(VSE_MANAGED_KEYS)
        if not raw:
            return {}
        data = json.loads(str(raw))
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError, AttributeError):
        return {}

def _vse_set_managed_meta(strip, meta: dict) -> None:
    try:
        if meta:
            strip[VSE_MANAGED_KEYS] = json.dumps(meta, sort_keys=True, separators=(",", ":"))
        else:
            del strip[VSE_MANAGED_KEYS]
    except (KeyError, TypeError, AttributeError):
        pass

def _vse_shift_managed_meta(strip, delta: int) -> None:
    delta = int(delta)
    if delta == 0:
        return
    meta = _vse_managed_meta(strip)
    if not meta:
        return
    changed = False
    for entry in meta.values():
        if not isinstance(entry, dict):
            continue
        frames = []
        for frame in entry.get("frames") or []:
            try:
                frames.append(int(round(float(frame))) + delta)
            except (TypeError, ValueError):
                pass
        keys = []
        for item in entry.get("keys") or []:
            try:
                keys.append([int(round(float(item[0]))) + delta, float(item[1])])
            except (TypeError, ValueError, IndexError):
                pass
        entry["frames"] = frames
        entry["keys"] = keys
        changed = True
    if changed:
        _vse_set_managed_meta(strip, meta)

def _vse_curve_keys(scene, strip, prop: str) -> list[list[float]]:
    try:
        ad = scene.animation_data
        if ad is None or ad.action is None:
            return []
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
        if cb is None:
            return []
        full = strip.path_from_id(prop)
        for fc in cb.fcurves:
            if fc.data_path == full and fc.array_index == 0:
                return [[float(k.co[0]), float(k.co[1])] for k in fc.keyframe_points]
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    return []

def _vse_volume_base(scene, strip) -> float:
    entry = _vse_managed_meta(strip).get("volume") or {}
    base = entry.get("base")
    if base is not None:
        return max(0.0, min(2.0, float(base)))
    keys = _vse_curve_keys(scene, strip, "volume")
    if keys:
        return max(0.0, min(2.0, max(value for _frame, value in keys)))
    return max(0.0, min(2.0, float(strip.volume)))

def _vse_detect_fade(scene, strip, prop: str, base: float):
    current = {int(round(frame)): float(value) for frame, value in _vse_curve_keys(scene, strip, prop)}
    if not current:
        return None
    start, end = _vse_span(strip)
    last = end - 1

    def near(a, b):
        return abs(float(a) - float(b)) <= 1e-4

    fade_in = 0
    if start in current and near(current[start], 0.0):
        candidates = [f for f in current if f > start and near(current[f], base)]
        if not candidates:
            return None
        fade_in = min(candidates) - start
    fade_out = 0
    if last in current and near(current[last], 0.0):
        candidates = [f for f in current if f < last and near(current[f], base)]
        if not candidates:
            return None
        fade_out = last - max(candidates)
    expected = set()
    if fade_in > 0:
        expected.update((start, start + fade_in))
    if fade_out > 0:
        expected.update((last - fade_out, last))
    if set(current) != expected:
        return None
    for frame in expected:
        want = 0.0 if frame in (start, last) else base
        if not near(current[frame], want):
            return None
    return {
        "fade_in_frames": int(fade_in),
        "fade_out_frames": int(fade_out),
        "frames": sorted(int(f) for f in expected),
    }

def _vse_existing_fade(scene, strip, prop: str, base: float) -> tuple[int, int]:
    entry = _vse_managed_meta(strip).get(prop) or {}
    if entry.get("frames"):
        return int(entry.get("fade_in_frames", 0) or 0), int(entry.get("fade_out_frames", 0) or 0)
    detected = _vse_detect_fade(scene, strip, prop, base)
    if detected is not None:
        return detected["fade_in_frames"], detected["fade_out_frames"]
    return 0, 0

def _vse_promote_legacy_fade(scene, strip, prop: str, base: float, legacy: dict) -> None:
    current = {
        int(round(frame)): float(value)
        for frame, value in _vse_curve_keys(scene, strip, prop)
    }
    entry = {
        "frames": [int(frame) for frame in legacy["frames"]],
        "keys": [
            [int(frame), round(current[int(frame)], 6)]
            for frame in legacy["frames"]
            if int(frame) in current
        ],
        "fade_in_frames": int(legacy["fade_in_frames"]),
        "fade_out_frames": int(legacy["fade_out_frames"]),
    }
    if prop == "volume":
        entry["base"] = float(base)
    meta = _vse_managed_meta(strip)
    meta[prop] = entry
    _vse_set_managed_meta(strip, meta)

def _vse_apply_fade(
    scene, strip, prop: str, fade_in: int, fade_out: int, base: float, keys: _KeyInsertLog
) -> dict:
    duration = int(strip.frame_final_duration)
    fade_in = int(fade_in or 0)
    fade_out = int(fade_out or 0)
    if fade_in < 0 or fade_out < 0:
        raise BridgeError("INVALID_PARAMS", "fade frames must be >= 0")
    if fade_in + fade_out > duration:
        raise BridgeError(
            "INVALID_PARAMS",
            f"fade_in_frames+fade_out_frames ({fade_in + fade_out}) exceed strip duration {duration}",
        )
    start, end = _vse_span(strip)
    current = {int(round(frame)): float(value) for frame, value in _vse_curve_keys(scene, strip, prop)}
    meta = _vse_managed_meta(strip)
    entry = meta.get(prop) or {}
    managed = set()
    for item in entry.get("keys") or []:
        try:
            frame = int(round(float(item[0])))
            value = float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if frame in current and abs(current[frame] - value) <= 1e-4:
            managed.add(frame)
    if not entry.get("keys"):
        detected = _vse_detect_fade(scene, strip, prop, base)
        if detected is not None:
            managed = set(detected["frames"])
    user = set(current) - managed

    new_frames = set()
    if fade_in > 0:
        new_frames.update((start, start + fade_in))
    if fade_out > 0:
        new_frames.update((end - 1 - fade_out, end - 1))
    new_frames = sorted(int(frame) for frame in new_frames)
    collisions = sorted(set(new_frames) & user)
    if collisions:
        raise BridgeError(
            "CONFLICT",
            f"Strip '{strip.name}' has user-authored {prop} keyframes at {collisions}; "
            f"the fade update would overwrite them. Remove those keys or keep the current fade.",
            {
                "property": prop,
                "volume_keyed": prop == "volume",
                "frames": collisions,
                "preserved_keys": len(user),
            },
        )

    replaced = sorted(managed & set(current))
    for frame in replaced:
        keys.remove(strip, prop, frame)

    previous = int(scene.frame_current)
    try:
        if fade_in > 0:
            scene.frame_set(start)
            setattr(strip, prop, 0.0)
            keys.insert(strip, prop, start)
            scene.frame_set(start + fade_in)
            setattr(strip, prop, base)
            keys.insert(strip, prop, start + fade_in)
        if fade_out > 0:
            scene.frame_set(end - 1 - fade_out)
            setattr(strip, prop, base)
            keys.insert(strip, prop, end - 1 - fade_out)
            scene.frame_set(end - 1)
            setattr(strip, prop, 0.0)
            keys.insert(strip, prop, end - 1)
        keys.set_interpolation("LINEAR")
    finally:
        scene.frame_set(previous)

    actual = {int(round(frame)): float(value) for frame, value in _vse_curve_keys(scene, strip, prop)}
    entry = {
        "frames": new_frames,
        "keys": [[frame, round(actual[frame], 6)] for frame in new_frames if frame in actual],
        "fade_in_frames": fade_in,
        "fade_out_frames": fade_out,
    }
    if prop == "volume":
        entry["base"] = float(base)
    meta[prop] = entry
    _vse_set_managed_meta(strip, meta)
    return {
        "property": prop,
        "fade_in_frames": fade_in,
        "fade_out_frames": fade_out,
        "frames": new_frames,
        "base": float(base),
        "replaced_keys": len(replaced),
        "preserved_keys": len(user),
    }

def _vse_scale_volume(scene, strip, new_base: float, keys: _KeyInsertLog) -> dict:
    new_base = max(0.0, min(2.0, float(new_base)))
    current = _vse_curve_keys(scene, strip, "volume")
    meta = _vse_managed_meta(strip)
    entry = meta.get("volume") or {}
    old_base = entry.get("base")
    if old_base is None or float(old_base) <= 0.0:
        old_base = max((value for _frame, value in current), default=float(strip.volume))
    old_base = float(old_base)
    recorded = {}
    for item in entry.get("keys") or []:
        try:
            recorded[int(round(float(item[0])))] = float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
    if not current:
        strip.volume = new_base
        entry["base"] = new_base
        entry["frames"] = []
        entry["keys"] = []
        meta["volume"] = entry
        _vse_set_managed_meta(strip, meta)
        return {
            "applied": False,
            "mode": "no_keys",
            "keys": 0,
            "old_base": old_base,
            "new_base": new_base,
            "reason": "the strip has no volume keys; the base volume was set",
        }
    managed = {
        int(round(frame))
        for frame, value in current
        if int(round(frame)) in recorded
        and abs(recorded[int(round(frame))] - float(value)) <= 1e-4
    }
    all_managed = managed == {int(round(frame)) for frame, _value in current}
    if old_base <= 0.0:
        fade_in = int(entry.get("fade_in_frames") or 0)
        fade_out = int(entry.get("fade_out_frames") or 0)
        if all_managed and (fade_in or fade_out):
            duration = int(strip.frame_final_duration)
            clamped_out = min(fade_out, duration)
            clamped_in = min(fade_in, max(0, duration - clamped_out))
            info = _vse_apply_fade(scene, strip, "volume", clamped_in, clamped_out, new_base, keys)
            strip.volume = new_base
            return {
                "applied": True,
                "mode": "fade_rebuilt",
                "keys": len(current),
                "old_base": old_base,
                "new_base": new_base,
                "fades": info,
            }
        if not all_managed:
            # User-authored all-zero automation: keep every key and say so.
            strip.volume = new_base
            entry["base"] = new_base
            meta["volume"] = entry
            _vse_set_managed_meta(strip, meta)
            return {
                "applied": False,
                "mode": "preserved",
                "keys": len(current),
                "preserved_keys": len(current),
                "old_base": old_base,
                "new_base": new_base,
                "reason": (
                    "the existing volume keys are all 0.0 (silent automation), so there is "
                    "no scale factor; the user keys were preserved and the audio stays silent"
                ),
            }
    ratio = (new_base / old_base) if old_base > 0.0 else None
    updated = []
    for frame, value in current:
        frame = int(round(frame))
        new_value = new_base if ratio is None else max(0.0, min(2.0, float(value) * ratio))
        keys.replace(strip, "volume", frame, new_value, scale=ratio)
        if frame in recorded and abs(recorded[frame] - float(value)) <= 1e-4:
            updated.append([frame, round(new_value, 6)])
    strip.volume = new_base
    entry["base"] = new_base
    if updated:
        entry["keys"] = updated
        entry["frames"] = [frame for frame, _value in updated]
    elif not entry.get("keys"):
        entry.setdefault("frames", [])
        entry.setdefault("keys", [])
    meta["volume"] = entry
    _vse_set_managed_meta(strip, meta)
    return {
        "applied": True,
        "mode": "scaled",
        "keys": len(current),
        "old_base": old_base,
        "new_base": new_base,
        "ratio": ratio,
        "managed_keys": len(updated),
    }

def _vse_key_alpha(scene, strip, fade_in: int, fade_out: int, keys: _KeyInsertLog) -> dict:
    return _vse_apply_fade(scene, strip, "blend_alpha", fade_in, fade_out, 1.0, keys)

def _vse_key_volume(scene, strip, fade_in: int, fade_out: int, keys: _KeyInsertLog, base=None) -> dict:
    if base is None:
        base = _vse_volume_base(scene, strip)
    return _vse_apply_fade(scene, strip, "volume", fade_in, fade_out, float(base), keys)

def _vse_reposition_fades(scene, strip, keys: _KeyInsertLog, previous_duration: int, existing=None):
    duration = int(strip.frame_final_duration)
    if duration == int(previous_duration):
        return None
    result = {}
    prop = "volume" if strip.type == "SOUND" else "blend_alpha"
    base = _vse_volume_base(scene, strip) if prop == "volume" else 1.0
    if existing is None:
        old_in, old_out = _vse_existing_fade(scene, strip, prop, base)
    else:
        old_in, old_out, _legacy = existing
        old_in, old_out = int(old_in or 0), int(old_out or 0)
    if old_in or old_out:
        fade_out = min(old_out, duration)
        fade_in = min(old_in, max(0, duration - fade_out))
        if prop == "volume":
            result["audio"] = _vse_key_volume(scene, strip, fade_in, fade_out, keys, base=base)
        else:
            result["video"] = _vse_key_alpha(scene, strip, fade_in, fade_out, keys)
    return result or None

def _vse_image_sequence_files(first_path: Path, count: int) -> list[Path]:
    count = int(count)
    if count < 1:
        raise BridgeError("INVALID_PARAMS", "frame_count must be >= 1")
    match = re.match(r"^(.*?)(\d+)(\.[^.]+)$", first_path.name)
    if match is None:
        if count != 1:
            raise BridgeError(
                "INVALID_PARAMS",
                f"Image sequence '{first_path.name}' has no numeric suffix for {count} frames",
            )
        return [first_path]
    prefix, digits, suffix = match.group(1), match.group(2), match.group(3)
    width = len(digits)
    start = int(digits)
    parent = first_path.parent
    try:
        existing_map = {os.path.normcase(n): n for n in os.listdir(parent)}
    except OSError:
        existing_map = {}
    files = []
    missing = []
    for i in range(count):
        name = f"{prefix}{start + i:0{width}d}{suffix}"
        actual = existing_map.get(os.path.normcase(name))
        if actual is None:
            missing.append(name)
            if len(missing) >= 5:
                break
        else:
            files.append(parent / actual)
    if missing:
        raise BridgeError(
            "NOT_FOUND",
            f"Image sequence is missing frame(s), first: {missing[0]}",
            {"missing": missing},
        )
    return files

_VSE_MEDIA_ITEM_KEYS = frozenset({
    "filepath", "kind", "name", "channel", "timeline_start", "frame_count",
    "source_start_frame", "source_end_frame", "duration_frames", "overlap_frames",
    "fade_in_frames", "fade_out_frames", "fit", "scale_x", "scale_y",
    "offset_x", "offset_y", "rotation_deg", "brightness", "saturation",
})
_VSE_AUDIO_ITEM_KEYS = frozenset({
    "filepath", "name", "channel", "timeline_start", "trim_start_seconds",
    "trim_end_seconds", "duration_frames", "fade_in_frames", "fade_out_frames",
    "volume", "pan",
})
_VSE_SUBTITLE_ITEM_KEYS = frozenset({
    "text", "font", "name", "channel", "timeline_start", "duration_frames",
    "font_size", "color", "box_color", "location_x", "location_y",
    "anchor_x", "anchor_y", "wrap_width", "box_margin", "line_spacing",
    "shadow", "outline", "box",
})


def _vse_reject_unknown_item_keys(item: dict, allowed: frozenset[str], label: str, index: int) -> None:
    if not isinstance(item, dict):
        raise BridgeError("INVALID_PARAMS", f"{label} items[{index}] must be an object")
    for key in item:
        if not isinstance(key, str) or key not in allowed:
            raise BridgeError("INVALID_PARAMS", f"Unknown parameter '{key}' in {label} items[{index}]")


def _vse_add_media_item(scene, se, item: dict, tx: _VseTransaction, index: int) -> dict:
    _vse_reject_unknown_item_keys(item, _VSE_MEDIA_ITEM_KEYS, "add_media", index)
    raw = item.get("filepath")
    path = validate_safe_path(raw)
    if not path.exists():
        raise BridgeError("NOT_FOUND", f"Media file does not exist: {path}")
    ext = platform_compat.ascii_lower(path.suffix)
    if ext in VSE_IMAGE_EXTS:
        kind = "image_sequence"
    elif ext in VSE_MOVIE_EXTS:
        kind = "movie"
    else:
        raise BridgeError("INVALID_PARAMS", f"Unsupported media extension: {ext}")
    name = _vse_validate_strip_name(str(item.get("name") or f"Media_{index:02d}"), "name")
    if se.strips.get(name) is not None:
        raise BridgeError("CONFLICT", f"Strip '{name}' already exists")
    channel = _opt_int(item, "channel", 1, lo=1, hi=128)
    if "timeline_start" in item:
        start = _opt_int(item, "timeline_start", 1, lo=1, hi=10_000_000)
    else:
        start = _vse_next_start(scene, se)
    overlap_frames = _opt_int(item, "overlap_frames", 0, lo=0, hi=100_000)
    start = int(start) - overlap_frames
    if start < 1:
        raise BridgeError("INVALID_PARAMS", f"timeline_start resolves to {start}; frames start at 1")

    files = None
    if kind == "image_sequence":
        count = _opt_int(item, "frame_count", 1, lo=1, hi=1_000_000)
        files = _vse_image_sequence_files(path, count)

    # Create on a free channel: Blender moves a strip to another channel when the
    # requested channel is already occupied at creation time, even if a later
    # source trim would remove the overlap.  The final requested channel is set
    # (and verified) after trimming.
    temp_channel = _vse_temp_channel(scene, exclude_names={name}, avoid={channel})
    if kind == "movie":
        strip = _vse_new_movie(scene, se, name, path, temp_channel, start)
        if not strip.get("_vse_auto_rate"):
            strip["_vse_source_fps"] = float(getattr(strip, "fps", 0.0) or 0.0)
    else:
        strip = se.strips.new_image(name=name, filepath=str(path), channel=temp_channel, frame_start=start)
        for extra in files[1:]:
            strip.elements.append(extra.name)
    tx.mark_created(strip)

    if (
        kind == "image_sequence"
        and files is not None
        and len(files) == 1
        and "duration_frames" in item
        and "source_start_frame" not in item
        and "source_end_frame" not in item
    ):
        hold_duration = _opt_int(item, "duration_frames", 1, lo=1, hi=10_000_000)
        strip.frame_final_duration = int(hold_duration)
        if int(strip.frame_final_duration) != int(hold_duration):
            raise BridgeError(
                "EXECUTION_ERROR",
                f"Blender kept {strip.frame_final_duration} frames instead of {hold_duration}",
            )
        trim = {
            "source_total": 1,
            "source_start": 0,
            "source_end": 1,
            "duration": int(hold_duration),
            "still_hold": True,
        }
    else:
        trim = _vse_apply_source_trim(
            strip,
            _opt_int(item, "source_start_frame", 0, lo=0, hi=10_000_000) if "source_start_frame" in item else None,
            _opt_int(item, "source_end_frame", 1, lo=1, hi=10_000_000) if "source_end_frame" in item else None,
            _opt_int(item, "duration_frames", 1, lo=1, hi=10_000_000) if "duration_frames" in item else None,
            scene=scene,
        )
    # The requested timeline_start is the first *visible* frame, not the source frame.
    _vse_place(strip, start)
    fit_raw = item.get("fit", "FIT")
    if fit_raw not in ("FIT", "STRETCH", "CROP", "NONE"):
        raise BridgeError("INVALID_PARAMS", "'fit' must be one of FIT|STRETCH|CROP|NONE")
    fit = _vse_apply_fit(strip, scene, str(fit_raw))
    transform = _vse_apply_transform(strip, item)
    if "brightness" in item:
        strip.color_multiply = _finite_number(item["brightness"], "brightness", 0.0, 4.0)
    if "saturation" in item:
        strip.color_saturation = _finite_number(item["saturation"], "saturation", 0.0, 4.0)
    fades = None
    fade_in = _opt_int(item, "fade_in_frames", 0, lo=0, hi=1_000_000)
    fade_out = _opt_int(item, "fade_out_frames", 0, lo=0, hi=1_000_000)
    if fade_in or fade_out:
        fades = _vse_key_alpha(scene, strip, fade_in, fade_out, tx.keys)
    _vse_check_channel(scene, channel, strip.frame_final_start, strip.frame_final_end, exclude={strip.name})
    _vse_move_strip(scene, strip, channel, start)
    _vse_extend_frame_end(scene, strip.frame_final_end - 1)
    source_fps = float(getattr(strip, "fps", 0.0) or 0.0) if kind == "movie" else None
    scene_fps = _vse_fps(scene)
    return {
        "name": strip.name,
        "kind": kind,
        "channel": int(strip.channel),
        "frame_start": int(strip.frame_final_start),
        "frame_end": int(strip.frame_final_end) - 1,
        "duration": int(strip.frame_final_duration),
        "source": trim,
        "fit": fit,
        "transform": transform,
        "fades": fades,
        "elements": len(strip.elements) if kind == "image_sequence" else 1,
        "source_fps": source_fps,
        "fps_mismatch": bool(
            kind == "movie" and source_fps and abs(source_fps - scene_fps) > 1e-4
        ),
        "auto_playback_rate": bool(strip.get("_vse_auto_rate")),
    }

def _vse_sound_channels(sound) -> int:
    raw = getattr(sound, "channels", None)
    if isinstance(raw, int):
        return int(raw)
    if isinstance(raw, str):
        mapping = {
            "MONO": 1,
            "STEREO": 2,
            "STEREO_LFE": 3,
            "SURROUND4": 4,
            "SURROUND5": 5,
            "SURROUND51": 6,
            "SURROUND61": 7,
            "SURROUND71": 8,
        }
        if platform_compat.ascii_upper(raw) in mapping:
            return mapping[platform_compat.ascii_upper(raw)]
    try:
        return int(round(float(aud.Sound.file(str(sound.filepath)).specs[1])))
    except Exception:
        return 0

def _vse_add_audio_item(scene, se, item: dict, tx: _VseTransaction, index: int) -> dict:
    _vse_reject_unknown_item_keys(item, _VSE_AUDIO_ITEM_KEYS, "audio", index)
    path = validate_safe_path(item.get("filepath"))
    if not path.exists():
        raise BridgeError("NOT_FOUND", f"Audio file does not exist: {path}")
    if platform_compat.ascii_lower(path.suffix) not in VSE_SOUND_EXTS:
        raise BridgeError("INVALID_PARAMS", f"Unsupported audio extension: {path.suffix}")
    name = _vse_validate_strip_name(str(item.get("name") or f"Audio_{index:02d}"), "name")
    existing = se.strips.get(name)
    if existing is not None:
        if existing.type != "SOUND":
            raise BridgeError("CONFLICT", f"Strip '{name}' exists and is not a SOUND strip")
        existing_path = Path(bpy.path.abspath(str(existing.sound.filepath)))
        if existing_path.resolve() != path.resolve():
            raise BridgeError(
                "CONFLICT",
                f"Strip '{name}' already exists with a different audio file; remove it first",
            )
        strip = existing
        original_channel = int(strip.channel)
        start = (
            _opt_int(item, "timeline_start", 1, lo=1, hi=10_000_000)
            if "timeline_start" in item
            else int(strip.frame_final_start)
        )
        if start < 1:
            raise BridgeError("INVALID_PARAMS", "timeline_start must be >= 1")
        _vse_park_strip(scene, strip)
    else:
        channel = _opt_int(item, "channel", 7, lo=1, hi=128)
        original_channel = channel
        if "timeline_start" in item:
            start = _opt_int(item, "timeline_start", 1, lo=1, hi=10_000_000)
        else:
            start = _vse_next_start(scene, se)
        start = int(start)
        if start < 1:
            raise BridgeError("INVALID_PARAMS", "timeline_start must be >= 1")
        temp_channel = _vse_temp_channel(scene, exclude_names={name}, avoid={channel})
        strip = se.strips.new_sound(name=name, filepath=str(path), channel=temp_channel, frame_start=start)
        tx.mark_created(strip)
    previous_span = _vse_span(strip) if existing is not None else None
    if existing is not None:
        existing_in, existing_out = _vse_existing_fade(
            scene, strip, "volume", _vse_volume_base(scene, strip)
        )
    else:
        existing_in, existing_out = 0, 0
    explicit_volume = "volume" in item
    volume_scale = None
    if explicit_volume:
        base_volume = _finite_number(item["volume"], "volume", 0.0, 2.0)
        if existing is not None:
            volume_scale = _vse_scale_volume(scene, strip, base_volume, tx.keys)
            if not volume_scale.get("keys"):
                volume_scale = None
        else:
            strip.volume = base_volume
    else:
        base_volume = _vse_volume_base(scene, strip) if existing is not None else 1.0
        strip.volume = base_volume
    pan = (
        _finite_number(item["pan"], "pan", -1.0, 1.0)
        if "pan" in item
        else (float(strip.pan) if existing is not None else 0.0)
    )
    strip.pan = pan

    fps = _vse_fps(scene)
    total = _vse_source_total(strip, scene)
    trim_start = _finite_number(item["trim_start_seconds"], "trim_start_seconds", 0.0, 100_000.0) if "trim_start_seconds" in item else None
    trim_end = _finite_number(item["trim_end_seconds"], "trim_end_seconds", 0.0, 100_000.0) if "trim_end_seconds" in item else None
    source_start = int(round(trim_start * fps)) if trim_start is not None else None
    source_end = int(round(trim_end * fps)) if trim_end is not None else None
    trim = _vse_apply_source_trim(
        strip,
        source_start,
        source_end,
        _opt_int(item, "duration_frames", 1, lo=1, hi=10_000_000) if "duration_frames" in item else None,
        scene=scene,
    )
    target_channel = (
        _opt_int(item, "channel", 1, lo=1, hi=128) if "channel" in item else original_channel
    )
    _vse_check_channel(
        scene, target_channel, start, start + int(strip.frame_final_duration), exclude={strip.name}
    )
    _vse_move_strip(scene, strip, target_channel, start)

    fades = None
    fade_in_provided = "fade_in_frames" in item
    fade_out_provided = "fade_out_frames" in item
    fade_requested = fade_in_provided or fade_out_provided
    if fade_requested:
        fade_in = _opt_int(item, "fade_in_frames", 0, lo=0, hi=1_000_000) if fade_in_provided else existing_in
        fade_out = _opt_int(item, "fade_out_frames", 0, lo=0, hi=1_000_000) if fade_out_provided else existing_out
        fades = _vse_key_volume(scene, strip, fade_in, fade_out, tx.keys, base=base_volume)
    elif existing is not None and (existing_in or existing_out) and previous_span != _vse_span(strip):
        # A trim/move changed the span; keep the existing fade intent but move the
        # managed keys to the new start/end instead of leaving them outside it.
        duration = int(strip.frame_final_duration)
        fade_out = min(existing_out, duration)
        fade_in = min(existing_in, max(0, duration - fade_out))
        fades = _vse_key_volume(scene, strip, fade_in, fade_out, tx.keys, base=base_volume)

    _vse_extend_frame_end(scene, strip.frame_final_end - 1)
    source_channels = _vse_sound_channels(strip.sound)
    volume_keyed = bool(_vse_curve_keys(scene, strip, "volume"))
    return {
        "name": strip.name,
        "channel": int(strip.channel),
        "frame_start": int(strip.frame_final_start),
        "frame_end": int(strip.frame_final_end) - 1,
        "duration": int(strip.frame_final_duration),
        "source_total": total,
        "source": trim,
        "volume": base_volume,
        "volume_keyed": volume_keyed,
        "effective_volume": round(_vse_volume_at(scene, strip, int(scene.frame_current)), 6),
        "pan": float(strip.pan),
        "pan_applied": True,
        "source_channels": source_channels,
        "fades": fades,
        "volume_scale": volume_scale,
        "sample_rate": int(strip.sound.samplerate),
        "updated": existing is not None,
    }

def _vse_subtitle_item(scene, se, item: dict, tx: _VseTransaction, index: int) -> dict:
    _vse_reject_unknown_item_keys(item, _VSE_SUBTITLE_ITEM_KEYS, "subtitle", index)
    name = _vse_validate_strip_name(str(item.get("name") or f"Sub_{index:02d}"), "name")
    existing = se.strips.get(name)
    if existing is not None and existing.type != "TEXT":
        raise BridgeError("CONFLICT", f"Strip '{name}' exists and is not a TEXT strip")
    if existing is not None:
        strip = existing
        text = str(item["text"]) if "text" in item else str(strip.text)
        _vse_validate_text(text)
        has_channel = "channel" in item
        channel = _opt_int(item, "channel", 6, lo=1, hi=128) if has_channel else int(strip.channel)
        start = (
            _opt_int(item, "timeline_start", 0, lo=1, hi=10_000_000)
            if "timeline_start" in item
            else int(strip.frame_final_start)
        )
        duration = (
            _opt_int(item, "duration_frames", 0, lo=1, hi=10_000_000)
            if "duration_frames" in item
            else int(strip.frame_final_duration)
        )
    else:
        text = str(item.get("text") or "")
        _vse_validate_text(text)
        channel = _opt_int(item, "channel", 6, lo=1, hi=128) if "channel" in item else 6
        start = (
            _opt_int(item, "timeline_start", 0, lo=1, hi=10_000_000)
            if "timeline_start" in item
            else int(scene.frame_start)
        )
        duration = (
            _opt_int(item, "duration_frames", 0, lo=1, hi=10_000_000)
            if "duration_frames" in item
            else 24
        )
    if start < 1 or duration < 1:
        raise BridgeError("INVALID_PARAMS", "Subtitle timeline_start and duration_frames must be >= 1")
    if existing is not None:
        _vse_park_strip(scene, strip)
    else:
        temp_channel = _vse_temp_channel(scene, exclude_names={name}, avoid={channel})
        strip = se.strips.new_effect(
            name=name, type="TEXT", channel=temp_channel, frame_start=start, length=duration
        )
        tx.mark_created(strip)
    if int(strip.frame_final_duration) != duration:
        # TextStrip.frame_final_duration is an integer RNA property; a float raises
        # TypeError and aborts an otherwise valid subtitle update.
        strip.frame_final_duration = int(duration)
    if "font" in item:
        font = _vse_font(item["font"])
        if font is not None:
            strip.font = font
    elif existing is None:
        font = _vse_font("default")
        if font is not None:
            strip.font = font
    strip.text = text
    if "font_size" in item:
        strip.font_size = _finite_number(item["font_size"], "font_size", 8.0, 400.0)
    elif existing is None:
        strip.font_size = 36.0
    if "color" in item:
        color = item["color"]
        if not isinstance(color, (list, tuple)) or len(color) != 3:
            raise BridgeError("INVALID_PARAMS", "color must be an array of 3 numbers in 0..1")
        color = [_finite_number(component, "color", 0.0, 1.0) for component in color]
        strip.color = (color[0], color[1], color[2], 1.0)
    elif existing is None:
        strip.color = (1.0, 1.0, 1.0, 1.0)
    if "location_x" in item:
        x = _finite_number(item["location_x"], "location_x")
    elif existing is not None:
        x = float(strip.location[0])
        if 0.02 - 1e-5 <= x < 0.02:
            x = 0.02
        elif 0.98 < x <= 0.98 + 1e-5:
            x = 0.98
    else:
        x = 0.5
    if "location_y" in item:
        y = _finite_number(item["location_y"], "location_y")
    elif existing is not None:
        y = float(strip.location[1])
        if 0.02 - 1e-5 <= y < 0.02:
            y = 0.02
        elif 0.98 < y <= 0.98 + 1e-5:
            y = 0.98
    else:
        y = 0.12
    if not (0.02 <= x <= 0.98 and 0.02 <= y <= 0.98):
        raise BridgeError(
            "INVALID_PARAMS",
            f"Subtitle location ({x}, {y}) violates the 0.02..0.98 safe margin",
        )
    strip.location = (x, y)
    anchor_x = item["anchor_x"] if "anchor_x" in item else (str(strip.anchor_x) if existing is not None else "CENTER")
    anchor_y = item["anchor_y"] if "anchor_y" in item else (str(strip.anchor_y) if existing is not None else "BOTTOM")
    if anchor_x not in ("LEFT", "CENTER", "RIGHT"):
        raise BridgeError("INVALID_PARAMS", "anchor_x must be one of LEFT|CENTER|RIGHT")
    if anchor_y not in ("TOP", "CENTER", "BOTTOM"):
        raise BridgeError("INVALID_PARAMS", "anchor_y must be one of TOP|CENTER|BOTTOM")
    strip.anchor_x = str(anchor_x)
    strip.anchor_y = str(anchor_y)
    if "wrap_width" in item:
        strip.wrap_width = _finite_number(item["wrap_width"], "wrap_width", 0.0, 2.0)
    elif existing is None:
        strip.wrap_width = 0.0
    if "shadow" in item or existing is None:
        strip.use_shadow = _opt_bool(item, "shadow", True)
    if existing is None:
        strip.shadow_color = (0.0, 0.0, 0.0, 0.85)
        strip.shadow_offset = 0.035
    if "outline" in item or existing is None:
        strip.use_outline = _opt_bool(item, "outline", True)
    if existing is None:
        strip.outline_color = (0.0, 0.0, 0.0, 1.0)
        strip.outline_width = 0.035
    if "box" in item or existing is None:
        strip.use_box = _opt_bool(item, "box", True)
    if "box_color" in item:
        box = item["box_color"]
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            raise BridgeError("INVALID_PARAMS", "box_color must be an array of 4 numbers in 0..1")
        box = [_finite_number(component, "box_color", 0.0, 1.0) for component in box]
        strip.box_color = (box[0], box[1], box[2], box[3])
    elif existing is None:
        strip.box_color = (0.0, 0.0, 0.0, 0.62)
    if "box_margin" in item:
        strip.box_margin = _finite_number(item["box_margin"], "box_margin", 0.0, 0.2)
    elif existing is None:
        strip.box_margin = 0.02
    if existing is None:
        strip.box_roundness = 0.18
    if "line_spacing" in item:
        strip.space_line = _finite_number(item["line_spacing"], "line_spacing", 0.5, 3.0)
    elif existing is None:
        strip.space_line = 1.05
    if existing is None:
        strip.blend_type = "ALPHA_OVER"
        strip.mute = False
    _vse_check_channel(scene, channel, start, start + int(strip.frame_final_duration), exclude={strip.name})
    _vse_move_strip(scene, strip, channel, start)
    if int(strip.frame_final_duration) != duration:
        raise BridgeError(
            "EXECUTION_ERROR",
            f"Subtitle '{strip.name}' kept {int(strip.frame_final_duration)} frames instead of {duration}",
        )
    if existing is not None:
        _vse_validate_dependent_effects(scene, se)
    _vse_extend_frame_end(scene, strip.frame_final_end - 1)
    return {
        "name": strip.name,
        "channel": int(strip.channel),
        "frame_start": int(strip.frame_final_start),
        "frame_end": int(strip.frame_final_end) - 1,
        "duration": int(strip.frame_final_duration),
        "text": str(strip.text),
        "font": strip.font.filepath if strip.font else None,
        "font_packed": bool(strip.font and strip.font.packed_file is not None),
        "font_size": float(strip.font_size),
        "location": [float(strip.location[0]), float(strip.location[1])],
        "anchor": [str(strip.anchor_x), str(strip.anchor_y)],
    }

def _vse_transition(scene, se, params: dict, tx: _VseTransaction) -> dict:
    kind = str(params.get("kind"))
    if kind == "cross":
        from_strip = _vse_find_strip(scene, params["from_strip"])
        to_strip = _vse_find_strip(scene, params["to_strip"])
        if from_strip.type == "SOUND" or to_strip.type == "SOUND":
            raise BridgeError("INVALID_PARAMS", "A CROSS transition needs two visual strips")
        if from_strip.channel == to_strip.channel:
            raise BridgeError(
                "CONFLICT",
                f"CROSS inputs '{from_strip.name}' and '{to_strip.name}' must be on different channels",
            )
        overlap = _opt_int(params, "overlap_frames", 0, lo=1, hi=100_000)
        shortest = min(int(from_strip.frame_final_duration), int(to_strip.frame_final_duration))
        if overlap < 1 or overlap > shortest:
            raise BridgeError(
                "INVALID_PARAMS",
                f"overlap_frames {overlap} must be 1..{shortest} (shortest input duration)",
            )
        desired = int(from_strip.frame_final_end) - overlap
        if desired < 1:
            raise BridgeError("INVALID_PARAMS", "CROSS would start before frame 1")
        default_cross_channel = max(int(from_strip.channel), int(to_strip.channel)) + 1
        cross_channel = (
            _opt_int(params, "channel", 1, lo=1, hi=128)
            if "channel" in params
            else default_cross_channel
        )
        if cross_channel > 128:
            raise BridgeError("INVALID_PARAMS", "CROSS channel exceeds 128")
        _vse_check_channel(
            scene,
            int(to_strip.channel),
            desired,
            desired + int(to_strip.frame_final_duration),
            exclude={to_strip.name, from_strip.name},
        )
        _vse_move_strip(scene, to_strip, int(to_strip.channel), desired)
        name = sanitize_name(f"Xfade_{from_strip.name}_{to_strip.name}")
        existing = se.strips.get(name)
        if existing is not None:
            raise BridgeError(
                "CONFLICT",
                f"CROSS strip '{name}' already exists; remove it with arrange op=remove before recreating",
            )
        temp_channel = _vse_temp_channel(scene, exclude_names={name}, avoid={cross_channel})
        cross = se.strips.new_effect(
            name=name,
            type="CROSS",
            channel=temp_channel,
            frame_start=int(to_strip.frame_final_start),
            length=overlap,
            input1=from_strip,
            input2=to_strip,
        )
        tx.mark_created(cross)
        _vse_check_channel(
            scene, cross_channel, cross.frame_final_start, cross.frame_final_end,
            exclude={cross.name, from_strip.name, to_strip.name},
        )
        _vse_move_strip(scene, cross, cross_channel, int(cross.frame_final_start))
        _vse_validate_dependent_effects(scene, se)
        _vse_extend_frame_end(scene, max(int(to_strip.frame_final_end), int(from_strip.frame_final_end)) - 1)
        return {
            "kind": "cross",
            "strip": cross.name,
            "from_strip": from_strip.name,
            "to_strip": to_strip.name,
            "channel": int(cross.channel),
            "frame_start": int(cross.frame_final_start),
            "frame_end": int(cross.frame_final_end) - 1,
            "duration": int(cross.frame_final_duration),
            "requested_overlap": overlap,
        }

    strip = _vse_find_strip(scene, params["strip_name"])
    fade_in_provided = "fade_in_frames" in params
    fade_out_provided = "fade_out_frames" in params
    fade_in_value = _opt_int(params, "fade_in_frames", 0, lo=0, hi=1_000_000) if fade_in_provided else None
    fade_out_value = _opt_int(params, "fade_out_frames", 0, lo=0, hi=1_000_000) if fade_out_provided else None
    is_sound = strip.type == "SOUND"
    do_audio = _opt_bool(params, "audio", is_sound)
    do_video = _opt_bool(params, "video", not is_sound)
    if not do_audio and not do_video:
        raise BridgeError("INVALID_PARAMS", "A fade needs audio=true and/or video=true")
    # Validate both targets before inserting any key so a mixed audio/video request
    # on one strip cannot leave a half-written keyframe set behind.
    if do_video and is_sound:
        raise BridgeError("INVALID_PARAMS", "video fade cannot target a SOUND strip")
    if do_audio and not is_sound:
        raise BridgeError("INVALID_PARAMS", "audio fade can only target a SOUND strip")
    result = {"kind": "fade", "strip": strip.name}
    if do_video:
        old_in, old_out = _vse_existing_fade(scene, strip, "blend_alpha", 1.0)
        fade_in = fade_in_value if fade_in_provided else old_in
        fade_out = fade_out_value if fade_out_provided else old_out
        result["video"] = _vse_key_alpha(scene, strip, fade_in, fade_out, tx.keys)
    if do_audio:
        base_volume = _vse_volume_base(scene, strip)
        old_in, old_out = _vse_existing_fade(scene, strip, "volume", base_volume)
        fade_in = fade_in_value if fade_in_provided else old_in
        fade_out = fade_out_value if fade_out_provided else old_out
        result["audio"] = _vse_key_volume(
            scene, strip, fade_in, fade_out, tx.keys, base=base_volume
        )
    return result

def _vse_color(scene, se, params: dict, tx: _VseTransaction) -> dict:
    channel = _opt_int(params, "channel", 5, lo=1, hi=128)
    targets = []
    if _opt_bool(params, "all_strips", False):
        targets = [s for s in se.strips if s.type in ("MOVIE", "IMAGE") and s.name != VSE_GRADE_STRIP]
    else:
        names = list(params.get("strip_names") or [])
        if params.get("strip_name"):
            names.append(params["strip_name"])
        for name in names:
            strip = _vse_find_strip(scene, name)
            if strip.type in ("MOVIE", "IMAGE"):
                targets.append(strip)
            elif strip.type == "TEXT":
                raise BridgeError(
                    "INVALID_PARAMS",
                    f"Color adjustment is not supported for TEXT strip '{strip.name}'",
                )
            else:
                raise BridgeError("INVALID_PARAMS", f"Strip '{name}' does not support colour correction")
    brightness = _finite_number(params["brightness"], "brightness", 0.0, 4.0) if "brightness" in params else None
    saturation = _finite_number(params["saturation"], "saturation", 0.0, 4.0) if "saturation" in params else None
    tint = params.get("tint") if "tint" in params else None
    if "tint" in params:
        if not isinstance(tint, (list, tuple)) or len(tint) != 3:
            raise BridgeError("INVALID_PARAMS", "tint must be an array of 3 numbers in 0..1")
        tint = [_finite_number(component, "tint", 0.0, 1.0) for component in tint]
    tint_strength = _finite_number(params["tint_strength"], "tint_strength", 0.0, 1.0) if "tint_strength" in params else None
    applied = []
    for strip in targets:
        if brightness is not None:
            strip.color_multiply = float(brightness)
        if saturation is not None:
            strip.color_saturation = float(saturation)
        applied.append(
            {
                "name": strip.name,
                "color_multiply": float(strip.color_multiply),
                "color_saturation": float(strip.color_saturation),
            }
        )
    grade = None
    if tint is not None:
        strength = 0.2 if tint_strength is None else tint_strength
        existing = se.strips.get(VSE_GRADE_STRIP)
        if existing is not None:
            grade = existing
            _vse_park_strip(scene, grade)
        else:
            temp_channel = _vse_temp_channel(scene, exclude_names={VSE_GRADE_STRIP}, avoid={channel})
            grade = se.strips.new_effect(
                name=VSE_GRADE_STRIP,
                type="COLOR",
                channel=temp_channel,
                frame_start=int(scene.frame_start),
                length=int(scene.frame_end) - int(scene.frame_start) + 1,
            )
            tx.mark_created(grade)
        grade.frame_final_duration = int(scene.frame_end) - int(scene.frame_start) + 1
        grade.color = (float(tint[0]), float(tint[1]), float(tint[2]))
        grade.blend_type = "MULTIPLY"
        grade.blend_alpha = strength
        _vse_check_channel(
            scene, channel, int(scene.frame_start), int(scene.frame_end) + 1, exclude={grade.name}
        )
        _vse_move_strip(scene, grade, channel, int(scene.frame_start))
        grade = {
            "name": grade.name,
            "channel": int(grade.channel),
            "frame_start": int(grade.frame_final_start),
            "frame_end": int(grade.frame_final_end) - 1,
            "tint": [float(tint[0]), float(tint[1]), float(tint[2])],
            "strength": strength,
        }
    return {"strips": applied, "global_grade": grade}

def _vse_ffmpeg_tools() -> tuple[str, str | None]:
    ffmpeg = os.environ.get("BLENDER_MCP_FFMPEG") or "ffmpeg"
    if not Path(ffmpeg).is_absolute():
        found = shutil.which(ffmpeg)
        if found is None:
            raise BridgeError("UNSUPPORTED", "ffmpeg was not found on PATH (BLENDER_MCP_FFMPEG)")
        ffmpeg = found
    ffprobe = os.environ.get("BLENDER_MCP_FFPROBE") or "ffprobe"
    if not Path(ffprobe).is_absolute():
        ffprobe = shutil.which(ffprobe)
    elif not Path(ffprobe).exists():
        ffprobe = None
    return ffmpeg, ffprobe

def _vse_ffmpeg_has_encoder(ffmpeg: str, encoder: str) -> tuple[bool, str]:
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=60
    )
    text = (proc.stdout or "") + (proc.stderr or "")
    return (encoder in text and proc.returncode == 0), text


def _vse_encoder_preflight(ffmpeg: str, encoder: str, preset: str, cq: int) -> dict:
    spec = VSE_ENCODER_SPECS[encoder]
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        *_vse_pre_input_args(encoder),
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=320x180:r=12",
        "-frames:v",
        "1",
        *spec.build_args(preset, cq),
    ]
    if spec.pixel_format:
        cmd.extend(["-pix_fmt", spec.pixel_format])
    cmd.extend(["-f", "null", "-"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {
            "ok": False,
            "encoder": encoder,
            "command": cmd,
            "stderr_tail": f"preflight failed to run: {exc}",
        }
    return {
        "ok": proc.returncode == 0,
        "encoder": encoder,
        "command": cmd,
        "stderr_tail": (proc.stderr or "")[-2000:],
    }

def _vse_ffprobe(ffprobe: str | None, path: Path) -> dict | None:
    if not ffprobe:
        return None
    try:
        proc = subprocess.run([ffprobe, "-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", str(path)], capture_output=True, text=True, timeout=180)
    except Exception as exc:
        return {"error": str(exc)}
    if proc.returncode != 0:
        return {"error": (proc.stderr or "")[-2000:]}
    try:
        return json.loads(proc.stdout)
    except Exception as exc:
        return {"error": f"ffprobe JSON parse failed: {exc}"}

def _vse_rate_fraction(fps: float):
    from fractions import Fraction

    return Fraction(float(fps)).limit_denominator(1001)

def _vse_rate_string(fps: float) -> str:
    rate = _vse_rate_fraction(fps)
    if rate.denominator == 1:
        return str(rate.numerator)
    return f"{rate.numerator}/{rate.denominator}"

def _vse_build_encode_cmd(
    ffmpeg: str,
    frames_dir: Path,
    wav: Path | None,
    mp4: Path,
    fps: float,
    frame_start: int,
    encoder: str,
    preset: str,
    cq: int,
    rate,
) -> list[str]:
    import wave

    spec = VSE_ENCODER_SPECS[encoder]
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "info",
        *_vse_pre_input_args(encoder),
        "-framerate",
        _vse_rate_string(fps),
        "-start_number",
        str(int(frame_start)),
        "-i",
        str(frames_dir / "frame_%04d.png"),
    ]
    if wav is not None:
        cmd.extend(["-i", str(wav)])
    cmd.extend(spec.build_args(preset, cq))
    if spec.pixel_format:
        cmd.extend(["-pix_fmt", spec.pixel_format])
    cmd.extend(["-movflags", "+faststart"])
    if wav is not None:
        cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000"])
        frame_count = len(list(frames_dir.glob("frame_*.png")))
        video_seconds = float(frame_count / rate) if frame_count else 0.0
        try:
            with wave.open(str(wav), "rb") as handle:
                audio_seconds = handle.getnframes() / float(handle.getframerate())
        except (OSError, EOFError, wave.Error):
            audio_seconds = video_seconds
        if audio_seconds >= video_seconds - 1e-9:
            cmd.append("-shortest")
    cmd.append(str(mp4))
    return cmd


def _vse_encoder_verified(
    chosen: str, probe: dict | None, final_cmd: list[str], final_log: str
) -> bool:
    try:
        codec_idx = final_cmd.index("-c:v")
    except ValueError:
        return False
    if codec_idx + 1 >= len(final_cmd) or final_cmd[codec_idx + 1] != chosen:
        return False
    if isinstance(probe, dict) and "error" not in probe:
        streams = probe.get("streams")
        if isinstance(streams, list):
            return any(
                isinstance(stream, dict)
                and stream.get("codec_type") == "video"
                and platform_compat.ascii_lower(str(stream.get("codec_name", "")))
                == "h264"
                for stream in streams
            )
    log_lower = platform_compat.ascii_lower(final_log)
    return "h264" in log_lower and chosen in final_log


def _vse_encode(frames_dir: Path, wav: Path | None, mp4: Path, fps: float, frame_start: int, params: dict) -> dict:
    ffmpeg, ffprobe = _vse_ffmpeg_tools()
    requested = params.get("encoder", "auto")
    if not isinstance(requested, str) or requested not in VSE_ENCODERS:
        raise BridgeError(
            "UNSUPPORTED",
            f"Unsupported encoder '{requested}'; expected one of {', '.join(VSE_ENCODERS)}",
        )
    explicit = requested != "auto"
    candidates = [requested] if explicit else list(platform_compat.vse_encoder_probe_order())
    preset = str(params.get("preset", "p5"))
    cq = int(params.get("cq", 19))
    rate = _vse_rate_fraction(fps)
    attempts = []
    encoders_text = ""
    encode_failed = False
    any_hw_failed = False
    chosen = None
    preflight = None
    final_cmd = None
    final_log = ""
    for candidate in candidates:
        listed, encoders_text = _vse_ffmpeg_has_encoder(ffmpeg, candidate)
        if not listed:
            attempts.append({"encoder": candidate, "stage": "listed", "ok": False})
            if candidate in VSE_HARDWARE_ENCODERS:
                any_hw_failed = True
            if explicit:
                raise BridgeError(
                    "UNSUPPORTED",
                    f"This ffmpeg build has no {candidate}; refusing to fall back to a different encoder",
                    {"encoders_tail": encoders_text[-3000:], "encoder_attempts": attempts},
                )
            continue
        pre = _vse_encoder_preflight(ffmpeg, candidate, preset, cq)
        attempts.append({"encoder": candidate, "stage": "preflight", "ok": bool(pre["ok"])})
        if not pre["ok"]:
            if candidate in VSE_HARDWARE_ENCODERS:
                any_hw_failed = True
            if explicit:
                raise BridgeError(
                    "UNSUPPORTED",
                    f"{candidate} is listed but the preflight encode failed; refusing to fall back to a different encoder",
                    pre,
                )
            continue
        cmd = _vse_build_encode_cmd(
            ffmpeg, frames_dir, wav, mp4, fps, frame_start, candidate, preset, cq, rate
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        log = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0 and mp4.exists() and mp4.stat().st_size > 0:
            chosen = candidate
            preflight = pre
            final_cmd = cmd
            final_log = log
            break
        attempts[-1]["stage"] = "encode"
        attempts[-1]["ok"] = False
        encode_failed = True
        if candidate in VSE_HARDWARE_ENCODERS:
            any_hw_failed = True
        if explicit:
            raise BridgeError(
                "EXECUTION_ERROR",
                f"{candidate} encode failed; no fallback to a different encoder was attempted",
                {"returncode": proc.returncode, "command": cmd, "log_tail": log[-4000:]},
            )
        try:
            if mp4.exists():
                mp4.unlink()
        except OSError:
            pass
    if chosen is None:
        details = {"encoders_tail": encoders_text[-3000:], "encoder_attempts": attempts}
        if encode_failed:
            raise BridgeError("EXECUTION_ERROR", "Every probed H.264 encoder failed during encode", details)
        raise BridgeError("UNSUPPORTED", "No usable H.264 encoder was found", details)
    if not mp4.exists() or mp4.stat().st_size == 0:
        raise BridgeError("EXECUTION_ERROR", f"ffmpeg reported success but '{mp4}' is missing/empty")
    probe = _vse_ffprobe(ffprobe, mp4)
    spec = VSE_ENCODER_SPECS[chosen]
    return {
        "ffmpeg": ffmpeg,
        "ffprobe_path": ffprobe,
        "command": final_cmd,
        "encoder": chosen,
        "hardware_accelerated": spec.hardware,
        "requested_encoder": requested,
        "encoder_verified": _vse_encoder_verified(
            chosen, probe, final_cmd or [], final_log
        ),
        "log_tail": final_log[-4000:],
        "mp4_size": int(mp4.stat().st_size),
        "ffprobe": probe,
        "preflight": preflight,
        "encoder_attempts": attempts,
        "cpu_fallback": requested == "auto" and chosen == "libx264" and any_hw_failed,
        "intel_fallback": requested == "auto" and chosen == "h264_qsv",
    }

def _vse_media_check(scene, se) -> list[dict]:
    missing = []
    for strip in se.strips:
        if strip.type == "IMAGE":
            directory = getattr(strip, "directory", "")
            if not directory:
                continue
            resolved_dir = Path(bpy.path.abspath(directory))
            missing.extend({"strip": strip.name, "file": str(resolved_dir / str(el.filename))} for el in strip.elements if not (resolved_dir / str(el.filename)).exists())
            continue
        filepath = str(strip.sound.filepath) if strip.type == "SOUND" and getattr(strip, "sound", None) is not None else getattr(strip, "filepath", "")
        if filepath:
            resolved = Path(bpy.path.abspath(filepath))
            if not resolved.exists():
                missing.append({"strip": strip.name, "file": str(resolved)})
    return missing

def _vse_volume_at(scene, strip, frame: int) -> float:
    try:
        ad = scene.animation_data
        if ad is not None and ad.action is not None:
            cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
            if cb is not None:
                prefix = strip.path_from_id("volume")
                for fc in cb.fcurves:
                    if fc.data_path == prefix and fc.array_index == 0:
                        return max(0.0, min(2.0, float(fc.evaluate(frame))))
    except Exception:
        pass
    return max(0.0, min(2.0, float(strip.volume)))

def _vse_mix_audio(scene, se, wav: Path, fps: float, frame_start: int, frame_end: int) -> dict:
    import wave

    rate = 48000
    frame_count = int(frame_end) - int(frame_start) + 1
    if frame_count <= 0:
        raise BridgeError("INVALID_PARAMS", "Audio mix range is empty")
    total_samples = max(1, int(round(frame_count / float(fps) * rate)))
    mix = np.zeros((total_samples, 2), dtype=np.float64)
    mixed_strips = []
    for strip in se.strips:
        if strip.type != "SOUND" or strip.mute:
            continue
        sound = getattr(strip, "sound", None)
        if sound is None:
            continue
        path = Path(bpy.path.abspath(str(sound.filepath)))
        if not path.exists():
            raise BridgeError(
                "NOT_FOUND",
                f"Audio file is missing: {path}",
                {"missing": [{"strip": strip.name, "file": str(path)}]},
            )
        try:
            clip = aud.Sound.file(str(path))
            source_rate = int(round(float(clip.specs[0])))
            if source_rate != rate:
                clip = clip.resample(rate)
            data = np.asarray(clip.data(), dtype=np.float64)
        except Exception as exc:
            raise BridgeError("EXECUTION_ERROR", f"Could not decode audio '{path}': {exc}")
        if data.ndim == 1:
            data = data.reshape(-1, 1)
        if data.shape[1] == 0:
            continue
        if data.shape[1] > 2:
            data = data[:, :2]
        s0, s1 = int(strip.frame_final_start), int(strip.frame_final_end)
        a = max(s0, int(frame_start))
        # frame_end is inclusive; frame_final_end is exclusive.  Using the
        # exclusive end here dropped the final render frame from the mix.
        b = min(s1, int(frame_end) + 1)
        if b <= a:
            continue
        offset = int(strip.frame_offset_start)
        source_start = int(round((a - s0 + offset) / float(fps) * rate))
        count = int(round((b - a) / float(fps) * rate))
        if count <= 0:
            continue
        seg = data[source_start:source_start + count]
        if seg.shape[0] < count:
            seg = np.vstack([seg, np.zeros((count - seg.shape[0], seg.shape[1]))])
        gains = np.empty(count, dtype=np.float64)
        for frame in range(a, b):
            i0 = max(0, min(count, int(round((frame - a) / float(fps) * rate))))
            i1 = max(i0, min(count, int(round((frame + 1 - a) / float(fps) * rate))))
            gains[i0:i1] = _vse_volume_at(scene, strip, frame)
        pan = max(-1.0, min(1.0, float(strip.pan)))
        left_gain = 1.0 - max(0.0, pan)
        right_gain = 1.0 + min(0.0, pan)
        if seg.shape[1] == 1:
            mono = seg[:, 0] * gains
            left = mono * left_gain
            right = mono * right_gain
        else:
            left = seg[:, 0] * gains * left_gain
            right = seg[:, 1] * gains * right_gain
        dest = int(round((a - int(frame_start)) / float(fps) * rate))
        end = min(total_samples, dest + count)
        if end <= dest:
            continue
        mix[dest:end, 0] += left[: end - dest]
        mix[dest:end, 1] += right[: end - dest]
        mixed_strips.append(strip.name)
    clipped = np.clip(mix, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(wav), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm.tobytes())
    return {
        "path": str(wav),
        "channels": 2,
        "sample_rate": rate,
        "sample_width": 2,
        "frames": int(total_samples),
        "duration_seconds": round(total_samples / float(rate), 4),
        "mixed_strips": mixed_strips,
        "source": "aud (CPU VSE mixdown)",
    }

def _vse_previous_outputs(output_dir: Path) -> list[str]:
    if not output_dir.exists():
        return []
    previous = [name for name in ("audio_mix.wav", "vse_edit.mp4") if (output_dir / name).is_file()]
    frames = output_dir / "frames"
    if frames.is_dir() and any(entry.is_file() for entry in frames.glob("frame_*.png")):
        previous.append("frames/frame_*.png")
    return previous

def _vse_outputs_untouched(exc: BridgeError, output_dir: Path, stage: str) -> BridgeError:
    details = dict(exc.details or {})
    previous = _vse_previous_outputs(output_dir)
    details.update({"stage": stage, "outputs_written": False, "outputs_from_this_call": False, "previous_outputs_preserved": bool(previous), "previous_outputs": previous, "note": "No output was written by this call; existing files in output_dir were left untouched."})
    return BridgeError(exc.code, exc.message, details)

def _vse_publish_failure_details(
    stage: str,
    previous: list[str],
    restore_failed: bool,
    leftover_outputs: list[str],
    backup: Path,
) -> dict:
    if leftover_outputs:
        note = (
            "Publishing failed; output from this call remains at: "
            + ", ".join(leftover_outputs)
            + "."
        )
        if restore_failed:
            note += (
                " At least one previous output could not be restored; "
                f"the backup remains at {backup}."
            )
        elif previous:
            note += " Previous outputs were restored."
    elif restore_failed:
        note = (
            "Publishing failed and at least one previous output could not be restored; "
            f"the backup remains at {backup}."
        )
    else:
        note = "No output from this call was kept; previous outputs were restored."
    return {
        "stage": "commit",
        "failed_stage": stage,
        "outputs_written": bool(leftover_outputs),
        "outputs_from_this_call": bool(leftover_outputs),
        "previous_outputs_preserved": bool(previous) and not restore_failed,
        "previous_outputs": previous,
        "leftover_outputs": leftover_outputs,
        "note": note,
    }

def _vse_replace_or_move(src: Path, dst: Path) -> None:
    try:
        os.replace(str(src), str(dst))
    except OSError as exc:
        if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17:
            shutil.move(str(src), str(dst))
        else:
            raise


def _vse_commit_render_outputs(
    output_dir: Path,
    temp_dir: Path,
    want_audio: bool,
    want_encode: bool,
    final_mp4_path: Path | None = None,
) -> tuple[Path, Path | None, Path | None]:
    final_frames = output_dir / "frames"
    temp_frames = temp_dir / "frames"
    final_wav = output_dir / "audio_mix.wav"
    temp_wav = temp_dir / "audio_mix.wav"
    final_mp4 = final_mp4_path if final_mp4_path is not None else (output_dir / "vse_edit.mp4")
    temp_mp4 = temp_dir / "vse_edit.mp4"
    if final_frames.exists() and not final_frames.is_dir():
        raise BridgeError(
            "CONFLICT",
            f"'{final_frames}' exists and is not a directory; refusing to replace it",
            {"path": str(final_frames), "outputs_written": False},
        )
    reserved_targets: list[Path] = [final_wav, output_dir / "vse_edit.mp4"]
    if final_mp4 not in reserved_targets:
        reserved_targets.append(final_mp4)
    for reserved in reserved_targets:
        if reserved.exists() and not reserved.is_file():
            raise BridgeError(
                "CONFLICT",
                f"'{reserved}' exists and is not a file; refusing to replace it",
                {"path": str(reserved), "outputs_written": False},
            )
    if final_frames.is_dir():
        for reserved in sorted(final_frames.glob("frame_*.png")):
            if not reserved.is_file():
                raise BridgeError(
                    "CONFLICT",
                    f"'{reserved}' exists and is not a file; refusing to replace it",
                    {"path": str(reserved), "outputs_written": False},
                )
    frames_existed = final_frames.is_dir()
    previous = _vse_previous_outputs(output_dir)
    backup = output_dir / f".vse_old_outputs_{secrets.token_hex(4)}"
    backup_frames = backup / "frames"
    old_frames: list[str] = []
    old_files: list[tuple[Path, Path]] = []
    published_frames: list[Path] = []
    published_files: list[Path] = []
    stage = "backup"
    try:
        backup_frames.mkdir(parents=True, exist_ok=True)
        if final_frames.exists():
            for old in sorted(final_frames.glob("frame_*.png")):
                os.replace(str(old), str(backup_frames / old.name))
                old_frames.append(old.name)
        backup_targets: list[tuple[Path, str]] = [
            (final_wav, "audio_mix.wav"),
            (output_dir / "vse_edit.mp4", "vse_edit.mp4"),
        ]
        if want_encode and final_mp4 != (output_dir / "vse_edit.mp4"):
            backup_targets.append((final_mp4, "custom_target.mp4"))
        for old, bname in backup_targets:
            if old.exists():
                bpath = backup / bname
                _vse_replace_or_move(old, bpath)
                old_files.append((old, bpath))

        stage = "frames"
        final_frames.mkdir(parents=True, exist_ok=True)
        for new in sorted(temp_frames.glob("frame_*.png")):
            target = final_frames / new.name
            os.replace(str(new), str(target))
            published_frames.append(target)

        stage = "audio"
        if want_audio and temp_wav.exists():
            os.replace(str(temp_wav), str(final_wav))
            published_files.append(final_wav)

        stage = "encode"
        if want_encode and temp_mp4.exists():
            final_mp4.parent.mkdir(parents=True, exist_ok=True)
            _vse_replace_or_move(temp_mp4, final_mp4)
            published_files.append(final_mp4)
    except Exception as exc:
        removed: set[Path] = set()
        overwritten: set[Path] = set()
        for target in published_frames + published_files:
            try:
                target.unlink()
                removed.add(target)
            except OSError:
                pass
        restore_failed = False
        if frames_existed:
            try:
                final_frames.mkdir(parents=True, exist_ok=True)
            except OSError:
                restore_failed = True
        for name in old_frames:
            restored = final_frames / name
            try:
                os.replace(str(backup_frames / name), str(restored))
                overwritten.add(restored)
            except OSError:
                restore_failed = True
        for restored, backup_path in old_files:
            try:
                restored.parent.mkdir(parents=True, exist_ok=True)
                _vse_replace_or_move(backup_path, restored)
                overwritten.add(restored)
            except OSError:
                restore_failed = True
        if not frames_existed:
            try:
                final_frames.rmdir()
            except OSError:
                pass
        leftover_outputs = [
            str(target)
            for target in published_frames + published_files
            if target not in removed
            and target not in overwritten
            and target.exists()
        ]
        if not restore_failed:
            shutil.rmtree(backup, ignore_errors=True)
        raise BridgeError(
            "EXECUTION_ERROR",
            f"Publishing VSE render outputs failed at {stage}: {type(exc).__name__}: {exc}",
            _vse_publish_failure_details(
                stage, previous, restore_failed, leftover_outputs, backup
            ),
        ) from exc
    shutil.rmtree(backup, ignore_errors=True)
    return final_frames, final_wav if want_audio else None, final_mp4 if want_encode else None

def _vse_render(scene, params: dict) -> dict:
    output_dir = validate_safe_path(params["output_dir"])
    se = _vse_se(scene)
    missing = _vse_media_check(scene, se) if se is not None else []
    if missing:
        raise _vse_outputs_untouched(
            BridgeError(
                "NOT_FOUND",
                f"Cannot render: {len(missing)} media file(s) are missing",
                {"missing": missing[:50]},
            ),
            output_dir,
            "media_check",
        )

    fps = _finite_number(params["fps"], "fps") if "fps" in params else float(scene.render.fps)
    fps_base = _finite_number(params["fps_base"], "fps_base") if "fps_base" in params else float(scene.render.fps_base)
    if fps_base <= 0.0:
        raise BridgeError("INVALID_PARAMS", "fps_base must be > 0")
    effective_fps = fps / fps_base
    frame_start = _opt_int(params, "frame_start", 1, lo=1, hi=VSE_FRAME_MAX) if "frame_start" in params else int(scene.frame_start)
    frame_end = _opt_int(params, "frame_end", 1, lo=1, hi=VSE_FRAME_MAX) if "frame_end" in params else int(scene.frame_end)
    if frame_start < 1 or frame_end < frame_start:
        raise BridgeError("INVALID_PARAMS", f"Invalid render range {frame_start}..{frame_end}")
    if not 1.0 <= effective_fps <= 240.0:
        raise BridgeError("INVALID_PARAMS", "effective fps (fps / fps_base) must be 1..240")
    resolution_x = _opt_int(params, "resolution_x", 16, lo=16, hi=7680) if "resolution_x" in params else None
    resolution_y = _opt_int(params, "resolution_y", 16, lo=16, hi=7680) if "resolution_y" in params else None
    resolution_percentage = (
        _opt_int(params, "resolution_percentage", 100, lo=1, hi=1000)
        if "resolution_percentage" in params
        else int(scene.render.resolution_percentage)
    )
    want_encode = _opt_bool(params, "encode", True)
    custom_mp4: Path | None = None
    if "filepath" in params:
        if not want_encode:
            raise BridgeError("INVALID_PARAMS", "vse_edit render 'filepath' requires encode=true")
        custom_mp4 = validate_safe_path(params["filepath"])
        if platform_compat.ascii_lower(custom_mp4.suffix) != ".mp4":
            raise BridgeError("INVALID_PARAMS", f"vse_edit render 'filepath' must end in .mp4 (got '{custom_mp4.suffix}')")
    encoder = params["encoder"] if "encoder" in params else "auto"
    if not isinstance(encoder, str):
        raise BridgeError("INVALID_PARAMS", "'encoder' must be a string")
    if encoder not in VSE_ENCODERS:
        raise BridgeError(
            "UNSUPPORTED",
            f"Unsupported encoder '{encoder}'; expected one of {', '.join(VSE_ENCODERS)}",
        )
    if output_dir.exists() and not output_dir.is_dir():
        raise BridgeError(
            "CONFLICT",
            f"output_dir '{output_dir}' exists and is not a directory",
            {"path": str(output_dir), "outputs_written": False},
        )
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BridgeError(
            "EXECUTION_ERROR",
            f"Cannot create output_dir '{output_dir}'",
            {"path": str(output_dir), "outputs_written": False, "reason": type(exc).__name__},
        ) from exc
    state = _vse_render_state(scene)
    previous_scene = _vse_activate(scene)
    temporary_camera = None
    temp_dir = None
    try:
        temp_dir = Path(tempfile.mkdtemp(prefix=".vse_render_", dir=str(output_dir)))
        frames_dir = temp_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)
        scene.render.fps = int(round(fps))
        scene.render.fps_base = fps_base
        if resolution_x is not None:
            scene.render.resolution_x = resolution_x
        if resolution_y is not None:
            scene.render.resolution_y = resolution_y
        scene.render.resolution_percentage = resolution_percentage
        scene.frame_start = frame_start
        scene.frame_end = frame_end
        scene.frame_set(frame_start)
        scene.render.use_sequencer = True
        scene.render.use_compositing = False
        scene.render.use_stamp = False
        scene.render.film_transparent = False
        img = scene.render.image_settings
        img.media_type = "IMAGE"
        img.file_format = "PNG"
        img.color_mode = "RGB"
        img.color_depth = "8"
        img.compression = 15
        vs = scene.view_settings
        vs.view_transform = "Standard"
        vs.look = "None"
        vs.exposure = 0.0
        vs.gamma = 1.0
        scene.render.filepath = str(frames_dir / "frame_")
        if scene.camera is None:
            # VSE renders still go through the render engine's camera check.  An
            # audio-only (or empty visual) timeline needs a temporary camera.
            camera_data = bpy.data.cameras.new("_vse_render_camera")
            camera_object = bpy.data.objects.new("_vse_render_camera", camera_data)
            scene.collection.objects.link(camera_object)
            scene.camera = camera_object
            temporary_camera = (camera_object, camera_data)
        bpy.ops.render.render(animation=True)

        frames = sorted(frames_dir.glob("frame_*.png"))
        expected = frame_end - frame_start + 1
        if len(frames) != expected:
            raise _vse_outputs_untouched(
                BridgeError(
                    "EXECUTION_ERROR",
                    f"VSE rendered {len(frames)} frames, expected {expected}",
                    {"frames_dir": str(frames_dir), "first": frames[0].name if frames else None},
                ),
                output_dir,
                "frames",
            )

        wav = None
        sound_strips = [s for s in se.strips if s.type == "SOUND"]
        audio_info = None
        want_audio = _opt_bool(params, "audio", True) and bool(sound_strips)
        if want_audio:
            wav = temp_dir / "audio_mix.wav"
            try:
                audio_info = _vse_mix_audio(scene, se, wav, effective_fps, frame_start, frame_end)
            except BridgeError as exc:
                raise _vse_outputs_untouched(exc, output_dir, "audio_mixdown") from exc

        encode = None
        mp4 = temp_dir / "vse_edit.mp4"
        if want_encode:
            try:
                encode = _vse_encode(frames_dir, wav, mp4, effective_fps, frame_start, params)
            except BridgeError as exc:
                raise _vse_outputs_untouched(exc, output_dir, "encode") from exc
        final_frames, final_wav, final_mp4 = _vse_commit_render_outputs(
            output_dir, temp_dir, want_audio, want_encode, final_mp4_path=custom_mp4
        )
        if audio_info is not None:
            audio_info["path"] = str(final_wav)
        if encode is not None:
            encode["path"] = str(final_mp4)
        probe = encode.get("ffprobe") if encode else None
        actual_encoder = encode.get("encoder") if encode else None
        return {
            "scene": scene.name,
            "output_dir": str(output_dir),
            "frames_dir": str(final_frames),
            "frame_start": frame_start,
            "frame_end": frame_end,
            "frame_count": len(frames),
            "fps": effective_fps,
            "fps_base": fps_base,
            "resolution": list(_vse_effective_res(scene)),
            "audio": audio_info,
            "mp4_path": str(final_mp4) if encode else None,
            "encoder": actual_encoder,
            "hardware_accelerated": bool(encode and encode.get("hardware_accelerated")),
            "encode": encode,
            "ffprobe": probe,
            "processing": {
                "vse_frames": {
                    "engine": "Blender Video Sequencer",
                    "device": "CPU",
                    "gpu_used": False,
                    "note": "The sequencer composites strips on the CPU by design",
                },
                "vse_audio_mixdown": {
                    "engine": "Blender Video Sequencer mixdown",
                    "device": "CPU",
                    "gpu_used": False,
                },
                "final_encode": {
                    "encoder": actual_encoder,
                    "hardware_accelerated": bool(encode and encode.get("hardware_accelerated")),
                    "vendor": VSE_ENCODER_VENDORS.get(actual_encoder) if actual_encoder else None,
                    "cpu_fallback": bool(encode and encode.get("cpu_fallback")),
                    "intel_fallback": bool(encode and encode.get("intel_fallback")),
                    "encoder_verified": bool(encode and encode.get("encoder_verified")),
                },
                "supplemental_3d_render": (
                    "Rendered before import by render_capture with Cycles GPU backends "
                    "(OPTIX/CUDA/METAL/HIP/ONEAPI) or CPU fallback; "
                    "not part of the VSE CPU composite"
                ),
            },
        }
    finally:
        if temp_dir is not None:
            shutil.rmtree(temp_dir, ignore_errors=True)
        _vse_restore_active(previous_scene)
        if temporary_camera is not None:
            try:
                scene.camera = None
            except Exception:
                pass
            try:
                bpy.data.objects.remove(temporary_camera[0], do_unlink=True)
            except Exception:
                pass
            try:
                bpy.data.cameras.remove(temporary_camera[1])
            except Exception:
                pass
        _vse_restore_render_state(scene, state)

def _vse_save(scene, params: dict) -> dict:
    path = validate_safe_blend_path(params["filepath"], for_write=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    make_relative = _opt_bool(params, "make_relative", True)
    try:
        bpy.ops.wm.save_as_mainfile(filepath=str(path), compress=True, relative_remap=make_relative)
    except Exception as exc:
        raise BridgeError("EXECUTION_ERROR", f"Saving '{path}' failed: {exc}")

    def _media_path(strip):
        if strip.type == "IMAGE":
            return str(getattr(strip, "directory", "") or "")
        if strip.type == "SOUND" and getattr(strip, "sound", None) is not None:
            return str(strip.sound.filepath or "")
        return str(getattr(strip, "filepath", "") or "")

    se = _vse_se(scene)
    absolute = [s.name for s in se.strips if _media_path(s) and not _media_path(s).startswith("//")]
    if make_relative and absolute:
        try:
            bpy.ops.file.make_paths_relative()
            bpy.ops.wm.save_as_mainfile(filepath=str(path), compress=True, relative_remap=True)
        except Exception as exc:
            raise BridgeError("EXECUTION_ERROR", f"Relative-path remap failed: {exc}")
    media = [{"strip": s.name, "type": s.type, "filepath": fp, "resolved": bpy.path.abspath(fp), "relative": fp.startswith("//")} for s in se.strips for fp in (_media_path(s),) if fp]
    absolute = [m["strip"] for m in media if not m["relative"]]
    fonts = [{"strip": s.name, "font": s.font.filepath if s.font else None, "packed": bool(s.font and s.font.packed_file is not None)} for s in se.strips if s.type == "TEXT"]
    return {"saved": str(path), "blend_filepath": bpy.data.filepath, "make_relative": make_relative, "absolute_strips": absolute, "media": media, "missing_media": _vse_media_check(scene, se), "fonts": fonts, "scenes": [s.name for s in bpy.data.scenes]}

def handle_vse_edit(_bridge, params: dict):
    action = str(params.get("action", ""))
    if action == "timeline":
        scene = _vse_scene(params, require_marked=False)
        se = _vse_se(scene, create=False)
        strips = sorted((_vse_strip_info(s, scene) for s in se.strips), key=lambda s: (s["channel"], s["frame_start"], s["name"])) if se is not None else []
        return {"action": "timeline", "scene": _vse_scene_info(scene), "strips": strips, "strip_count": len(strips), "missing_media": _vse_media_check(scene, se) if se is not None else [], "gpu": _vse_gpu_info(), "blender_version": bpy.app.version_string}
    if action == "setup":
        if "scene_name" in params:
            raw_scene_name = params["scene_name"]
            if not isinstance(raw_scene_name, str) or not raw_scene_name.strip():
                raise BridgeError("INVALID_PARAMS", "'scene_name' must be a non-empty string")
            name = raw_scene_name
        else:
            name = bpy.context.scene.name
        reset = _opt_bool(params, "reset", False)
        adopt_existing = _opt_bool(params, "adopt_existing", False)
        adopt = adopt_existing and not reset
        scene = bpy.data.scenes.get(name)
        created = False
        has_strips = False
        if scene is None:
            if adopt:
                raise BridgeError("NOT_FOUND", f"Scene '{name}' does not exist; omit adopt_existing to create it with the setup defaults")
        else:
            se = scene.sequence_editor
            has_strips = se is not None and len(se.strips) > 0
            if has_strips and not reset and not adopt_existing:
                raise BridgeError("CONFLICT", f"Scene '{name}' already has {len(se.strips)} strips; pass reset=true to clear this dedicated scene or adopt_existing=true to edit it")

        def pick_int(key, default, lo, hi, current=None):
            if key in params:
                return _opt_int(params, key, default, lo=lo, hi=hi)
            if adopt and current is not None:
                value = int(current)
                if value < lo or value > hi:
                    raise BridgeError("INVALID_PARAMS", f"'{key}' must be an integer in {lo}..{hi}")
                return value
            return default

        def pick_float(key, default, lo, hi, current=None):
            if key in params:
                return _finite_number(params[key], key, lo, hi)
            if adopt and current is not None:
                value = float(current)
                if not math.isfinite(value) or value < lo or value > hi:
                    raise BridgeError("INVALID_PARAMS", f"'{key}' must be a finite number in {lo}..{hi}")
                return value
            return default

        def pick_frame(key, default, current):
            if key in params:
                return _opt_int(params, key, default, lo=1, hi=VSE_FRAME_MAX)
            return int(current) if adopt and current is not None else default

        cur_render = scene.render if scene is not None else None
        fps = pick_int("fps", 12, 1, 240, cur_render.fps if cur_render is not None else None)
        fps_base = pick_float("fps_base", 1.0, 0.01, 100.0, cur_render.fps_base if cur_render is not None else None)
        resolution_x = pick_int("resolution_x", 960, 16, 7680, cur_render.resolution_x if cur_render is not None else None)
        resolution_y = pick_int("resolution_y", 540, 16, 7680, cur_render.resolution_y if cur_render is not None else None)
        resolution_percentage = pick_int("resolution_percentage", 100, 1, 1000, cur_render.resolution_percentage if cur_render is not None else None)
        frame_start = pick_frame("frame_start", 1, scene.frame_start if scene is not None else None)
        frame_end = pick_frame("frame_end", 96, scene.frame_end if scene is not None else None)
        frame_current = (
            _opt_int(params, "frame_current", 1, lo=1, hi=VSE_FRAME_MAX)
            if "frame_current" in params
            else None
        )
        if frame_end < frame_start:
            raise BridgeError("INVALID_PARAMS", f"frame_end ({frame_end}) must not be less than frame_start ({frame_start})")

        if scene is None:
            scene, created = bpy.data.scenes.new(name), True
        elif reset and has_strips:
            _vse_remove_strips(scene.sequence_editor, list(scene.sequence_editor.strips))
        scene.render.fps = fps
        scene.render.fps_base = fps_base
        scene.render.resolution_x = resolution_x
        scene.render.resolution_y = resolution_y
        scene.render.resolution_percentage = resolution_percentage
        scene.frame_start = frame_start
        scene.frame_end = frame_end
        if frame_current is not None:
            scene.frame_set(int(frame_current))
        if not adopt:
            scene.render.use_sequencer, scene.render.use_compositing, scene.render.use_stamp, scene.render.film_transparent = True, False, False, False
            img, vs = scene.render.image_settings, scene.view_settings
            img.media_type, img.file_format, img.color_mode, img.color_depth = "IMAGE", "PNG", "RGB", "8"
            vs.view_transform, vs.look = "Standard", "None"
        scene[VSE_EDIT_MARKER], scene["_vse_edit_version"] = True, 1
        se = _vse_se(scene)
        return {"action": "setup", "created": created, "reset": reset, "scene": _vse_scene_info(scene), "strip_count": len(se.strips) if se is not None else 0}
    scene = _vse_scene(params, require_marked=True)
    se_created = scene.sequence_editor is None
    se = _vse_se(scene)
    if action == "add_media":
        with _VseTransaction(scene, se_created) as tx:
            items = [_vse_add_media_item(scene, se, item, tx, i) for i, item in enumerate(params.get("items") or [])]
        return {"action": "add_media", "scene": _vse_scene_info(scene), "items": items, "timeline_end": int(scene.frame_end)}
    if action == "trim":
        with _VseTransaction(scene, se_created) as tx:
            strip = _vse_find_strip(scene, params["strip_name"])
            is_sound = strip.type == "SOUND"
            if is_sound and any(k in params for k in ("fit", "scale_x", "scale_y", "offset_x", "offset_y", "rotation_deg", "brightness", "saturation")):
                raise BridgeError("INVALID_PARAMS", f"trim cannot apply visual transform/fit/colour options to SOUND strip '{strip.name}'")
            original_start, original_duration = int(strip.frame_final_start), int(strip.frame_final_duration)
            fade_prop = "volume" if is_sound else "blend_alpha"
            fade_base = _vse_volume_base(scene, strip) if is_sound else 1.0
            fade_entry = _vse_managed_meta(strip).get(fade_prop) or {}
            legacy_fade = None if fade_entry.get("keys") else _vse_detect_fade(scene, strip, fade_prop, fade_base)
            if legacy_fade is not None:
                _vse_promote_legacy_fade(scene, strip, fade_prop, fade_base, legacy_fade)
            old_in, old_out = _vse_existing_fade(scene, strip, fade_prop, fade_base)
            existing_fade = (old_in, old_out, None)
            trim = _vse_apply_source_trim(
                strip,
                _opt_int(params, "source_start_frame", 0, lo=0, hi=10_000_000) if "source_start_frame" in params else None,
                _opt_int(params, "source_end_frame", 1, lo=1, hi=10_000_000) if "source_end_frame" in params else None,
                _opt_int(params, "duration_frames", 1, lo=1, hi=10_000_000) if "duration_frames" in params else None,
                scene=scene,
            )
            target_channel = _opt_int(params, "channel", 1, lo=1, hi=128) if "channel" in params else int(strip.channel)
            target_start = _opt_int(params, "timeline_start", 1, lo=1, hi=10_000_000) if "timeline_start" in params else original_start
            fit, transform = None, {}
            if not is_sound:
                if "fit" in params:
                    fit_raw = params["fit"]
                    if fit_raw not in ("FIT", "STRETCH", "CROP", "NONE"):
                        raise BridgeError("INVALID_PARAMS", "'fit' must be one of FIT|STRETCH|CROP|NONE")
                    fit = _vse_apply_fit(strip, scene, str(fit_raw))
                transform = _vse_apply_transform(strip, params)
                if "brightness" in params:
                    strip.color_multiply = _finite_number(params["brightness"], "brightness", 0.0, 4.0)
                if "saturation" in params:
                    strip.color_saturation = _finite_number(params["saturation"], "saturation", 0.0, 4.0)
            if "mute" in params:
                strip.mute = _opt_bool(params, "mute", False)
            _vse_check_channel(scene, target_channel, target_start, target_start + int(strip.frame_final_duration), exclude={strip.name})
            _vse_move_strip(scene, strip, target_channel, target_start)
            _vse_validate_dependent_effects(scene, se)
            fades = _vse_reposition_fades(scene, strip, tx.keys, original_duration, existing=existing_fade)
            _vse_extend_frame_end(scene, strip.frame_final_end - 1)
        return {"action": "trim", "strip": _vse_strip_info(strip, scene), "source": trim, "fit": fit, "transform": transform, "fades": fades}
    if action == "arrange":
        op = str(params.get("op"))
        names = list(params.get("strip_names") or [])
        if params.get("strip_name"):
            names.append(params["strip_name"])
        if op == "place":
            order = list(params.get("order") or names)
            if not order:
                raise BridgeError("INVALID_PARAMS", "arrange place needs order or strip names")
            if len(set(order)) != len(order):
                raise BridgeError("INVALID_PARAMS", "arrange place order contains duplicate names; nothing was moved")
            strips = [_vse_find_strip(scene, name) for name in order]
            channel = _opt_int(params, "channel", 1, lo=1, hi=128) if "channel" in params else None
            cursor = _opt_int(params, "timeline_start", 1, lo=1, hi=10_000_000) if "timeline_start" in params else int(scene.frame_start)
            gap = _opt_int(params, "gap_frames", 0, lo=0, hi=100_000) if "gap_frames" in params else 0
            planned = []
            for strip in strips:
                planned.append((strip, cursor, cursor + int(strip.frame_final_duration), channel if channel is not None else int(strip.channel)))
                cursor += int(strip.frame_final_duration) + gap
            order_names = {s.name for s in strips}
            for strip, p_start, p_end, p_channel in planned:
                for other, o_start, o_end, o_channel in planned:
                    if other is not strip and other.name > strip.name and o_channel == p_channel and _vse_overlaps(p_start, p_end, o_start, o_end):
                        raise BridgeError("CONFLICT", f"Planned strips '{strip.name}' and '{other.name}' overlap on channel {p_channel}")
                for other in se.strips:
                    if other.name not in order_names and other.channel == p_channel and _vse_overlaps(p_start, p_end, *_vse_span(other)):
                        raise BridgeError("CONFLICT", f"Placing '{strip.name}' on channel {p_channel} would overlap '{other.name}'")
            with _VseTransaction(scene, se_created) as tx:
                final_channels = {p_channel for _s, _a, _b, p_channel in planned}
                for strip, _a, _b, _c in planned:
                    _vse_park_strip(scene, strip, avoid=final_channels)
                for strip, p_start, _b, _c in planned:
                    _vse_place(strip, p_start)
                for strip, p_start, _b, p_channel in planned:
                    if int(strip.channel) != p_channel:
                        strip.channel = p_channel
                        if int(strip.channel) != p_channel:
                            raise BridgeError("CONFLICT", f"Channel {p_channel} is occupied; Blender moved strip '{strip.name}' to channel {int(strip.channel)}")
                    if int(strip.frame_final_start) != p_start:
                        raise BridgeError("EXECUTION_ERROR", f"Strip '{strip.name}' ended at frame {int(strip.frame_final_start)} instead of {p_start}")
                    _vse_extend_frame_end(scene, strip.frame_final_end - 1)
                _vse_validate_dependent_effects(scene, se)
            return {"action": "arrange", "op": op, "items": [_vse_strip_info(s, scene) for s, _a, _b, _c in planned]}
        if op in ("remove", "mute", "unmute", "fit"):
            if not names:
                raise BridgeError("INVALID_PARAMS", f"arrange {op} needs strip_name or strip_names")
            if len(set(names)) != len(names):
                raise BridgeError("INVALID_PARAMS", "arrange strip_names contains duplicate names; nothing was removed")
            strips = [_vse_find_strip(scene, name) for name in names]
            if op == "remove":
                removed = [s.name for s in strips]
                _vse_remove_strips(se, strips)
                return {"action": "arrange", "op": op, "removed": removed}
            if op in ("mute", "unmute"):
                for strip in strips:
                    strip.mute = op == "mute"
                return {"action": "arrange", "op": op, "items": [s.name for s in strips]}
            fit_raw = params.get("fit", "FIT")
            if fit_raw not in ("FIT", "STRETCH", "CROP", "NONE"):
                raise BridgeError("INVALID_PARAMS", "'fit' must be one of FIT|STRETCH|CROP|NONE")
            fit = str(fit_raw)
            return {"action": "arrange", "op": op, "items": [{"name": s.name, "fit": _vse_apply_fit(s, scene, fit)} for s in strips]}
        raise BridgeError("INVALID_PARAMS", f"Unknown arrange op '{op}'")
    if action == "subtitle":
        with _VseTransaction(scene, se_created) as tx:
            items = [_vse_subtitle_item(scene, se, item, tx, i) for i, item in enumerate(params.get("items") or [])]
        return {"action": "subtitle", "scene": _vse_scene_info(scene), "items": items}
    if action == "audio":
        with _VseTransaction(scene, se_created) as tx:
            items = [_vse_add_audio_item(scene, se, item, tx, i) for i, item in enumerate(params.get("items") or [])]
        return {"action": "audio", "scene": _vse_scene_info(scene), "items": items}
    if action == "transition":
        with _VseTransaction(scene, se_created) as tx:
            result = _vse_transition(scene, se, params, tx)
        return {"action": "transition", "result": result}
    if action == "color":
        with _VseTransaction(scene, se_created) as tx:
            result = _vse_color(scene, se, params, tx)
        return {"action": "color", **result}
    if action == "render":
        return {"action": "render", **_vse_render(scene, params)}
    if action == "save":
        return {"action": "save", **_vse_save(scene, params)}
    raise BridgeError("INVALID_PARAMS", f"Unknown vse_edit action '{action}'")
