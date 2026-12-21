import copy
import ctypes
import hmac
import itertools
import json
import math
import os
import queue
import secrets
import socket
import socketserver
import sys
import threading
import time
import traceback
import types
from pathlib import Path

import bmesh
import bpy
import mathutils

from .errors import BridgeError
from .security import sanitize_name, validate_safe_path, write_instance_json_atomic

from .common import SceneStateSnapshot, _finite_number, _opt_bool, _opt_int, _optional_request_id, get_rotation_deg, set_rotation_deg, to_json_safe

from .scene import handle_scene_manage, handle_scene_read

from .materials import handle_material_crud

from .objects import handle_collection_crud, handle_modifier_crud, handle_object_create, handle_object_delete, handle_object_read, handle_object_update

from .rig import handle_armature_pose

from .camera import handle_camera_timeline

from .render import handle_render_capture

from .vse import handle_vse_edit


SINGLETON_MOD_KEY = "_rust_blender_mcp_bridge_singleton"

HELLO_MAX_BYTES = 4096

HELLO_TIMEOUT_S = 2.0

MAX_LINE_BYTES = 16 * 1024 * 1024

MAX_CONNS = 8

SYNCHRONIZE_ACCESS = 0x00100000


WAIT_TIMEOUT = 0x00000102

class _ExecTimeout(BaseException):
    pass


def _reject_json_constant(token: str):
    raise BridgeError("INVALID_PARAMS", f"Non-finite JSON number '{token}' is not allowed")


def _parse_finite_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise BridgeError("INVALID_PARAMS", f"Non-finite JSON number '{token}' is not allowed")
    return val


try:
    _SET_ASYNC_EXC = ctypes.pythonapi.PyThreadState_SetAsyncExc
    _SET_ASYNC_EXC.argtypes = [ctypes.c_ulong, ctypes.py_object]
    _SET_ASYNC_EXC.restype = ctypes.c_int
    _CLEAR_ASYNC_EXC = ctypes.PYFUNCTYPE(ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p)(
        ("PyThreadState_SetAsyncExc", ctypes.pythonapi)
    )
except Exception:  # pragma: no cover - non-CPython runtime
    _SET_ASYNC_EXC = None
    _CLEAR_ASYNC_EXC = None


def _inject_async_exc(thread_id: int, exc_type) -> int:
    if _SET_ASYNC_EXC is None:
        return 0
    try:
        return int(_SET_ASYNC_EXC(ctypes.c_ulong(thread_id), ctypes.py_object(exc_type)))
    except Exception:
        return 0


def _clear_async_exc(thread_id: int) -> int:
    if _CLEAR_ASYNC_EXC is None:
        return 0
    try:
        return int(_CLEAR_ASYNC_EXC(ctypes.c_ulong(thread_id), None))
    except Exception:
        return 0


def handle_execute_bpy(_bridge, params: dict):
    if os.environ.get("BLENDER_ALLOW_EXEC_BPY", "true").lower() in ("0", "false", "no"):
        raise BridgeError("UNSUPPORTED", "execute_bpy disabled by BLENDER_ALLOW_EXEC_BPY=false")
    code = params.get("code", "")
    if not isinstance(code, str):
        raise BridgeError("INVALID_PARAMS", "'code' must be a string")
    timeout_s = _opt_int(params, "timeout_ms", 30000, lo=1) / 1000.0
    compiled = compile(code, "<execute_bpy>", "exec")
    deadline = time.monotonic() + timeout_s

    def _trace(_frame, _event, _arg):
        if time.monotonic() > deadline:
            raise _ExecTimeout(f"execute_bpy timed out after {timeout_s:.3f}s")
        return _trace

    scope = {
        "bpy": bpy,
        "bmesh": bmesh,
        "mathutils": mathutils,
        "result": None,
        "mcp_helpers": {
            "sanitize_name": sanitize_name,
            "set_rotation_deg": set_rotation_deg,
            "get_rotation_deg": get_rotation_deg,
            "validate_safe_path": validate_safe_path,
        },
    }
    main_tid = target_tid = threading.get_ident()
    state = {"done": False, "timer": None}
    state_lock = threading.Lock()

    def _watchdog():
        with state_lock:
            if state["done"]:
                return
            _inject_async_exc(target_tid, _ExecTimeout)
            retry = threading.Timer(min(0.05, max(0.005, timeout_s / 4.0)), _watchdog)
            retry.daemon = True
            state["timer"] = retry
        retry.start()

    timer = threading.Timer(timeout_s, _watchdog)
    timer.daemon = True
    state["timer"] = timer
    timed_out = False
    timeout_msg = f"execute_bpy timed out after {timeout_s:.3f}s"
    orig_sleep = time.sleep

    def _deadline_sleep(seconds):
        if state["done"] or threading.get_ident() != main_tid:
            return orig_sleep(seconds)
        secs = float(seconds)
        if math.isnan(secs) or secs < 0.0:
            raise ValueError("sleep length must be non-negative")
        end_at = time.monotonic() + secs
        while True:
            now = time.monotonic()
            if now >= deadline:
                raise _ExecTimeout(timeout_msg)
            rem = end_at - now
            if rem <= 0.0:
                return
            orig_sleep(min(0.05, rem, max(0.001, deadline - now)))

    try:
        time.sleep = _deadline_sleep
        timer.start()
        sys.settrace(_trace)
        try:
            exec(compiled, scope, scope)
        except _ExecTimeout as exc:
            timed_out = True
            timeout_msg = str(exc) or timeout_msg
    except _ExecTimeout as exc:
        timed_out = True
        timeout_msg = str(exc) or timeout_msg
    finally:
        cleaned = False
        while not cleaned:
            try:
                sys.settrace(None)
                time.sleep = orig_sleep
                with state_lock:
                    state["done"] = True
                    pending_timer = state.get("timer")
                if pending_timer is not None:
                    pending_timer.cancel()
                timer.cancel()
                _clear_async_exc(main_tid)
                cleaned = True
            except _ExecTimeout as exc:
                timed_out = True
                timeout_msg = str(exc) or timeout_msg
    if timed_out or time.monotonic() > deadline:
        raise BridgeError("TIMEOUT", timeout_msg)
    return {"value": to_json_safe(scope.get("result"))}

def _ok(req_id, result: dict) -> dict:
    return {"id": req_id, "ok": True, "result": result}


def _err(req_id, code: str, message: str, details=None) -> dict:
    error = {"code": code, "message": message}
    if details is not None:
        error["details"] = details
    return {"id": req_id, "ok": False, "error": error}


def _line_payload_len(buf: bytearray, end: int) -> int:
    if end > 0 and buf[end - 1] == 0x0D:
        return end - 1
    return end


class _BufferedSocketLines:
    def __init__(self, conn: socket.socket):
        self.conn = conn
        self.buf = bytearray()

    def readline(self, max_bytes: int, deadline: float | None = None) -> bytes | None:
        search_from = 0
        while True:
            nl = self.buf.find(b"\n", search_from)
            if nl != -1:
                if _line_payload_len(self.buf, nl) > max_bytes:
                    raise BridgeError("IO_ERROR", "Line exceeded size limit")
                line = bytes(self.buf[:nl])
                del self.buf[: nl + 1]
                return line
            if _line_payload_len(self.buf, len(self.buf)) > max_bytes:
                raise BridgeError("IO_ERROR", "Line exceeded size limit")
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    raise BridgeError("TIMEOUT", "Handshake deadline exceeded")
                self.conn.settimeout(max(0.01, rem))
            search_from = len(self.buf)
            chunk = self.conn.recv(65536)
            if not chunk:
                if not self.buf:
                    return None
                line = bytes(self.buf)
                self.buf.clear()
                if _line_payload_len(line, len(line)) > max_bytes:
                    raise BridgeError("IO_ERROR", "Line exceeded size limit")
                return line
            self.buf.extend(chunk)

def _posix_parent_alive(parent_pid: int, direct_parent: bool, getppid=None, kill=None) -> bool:
    if parent_pid <= 0:
        return False
    getppid = getppid or os.getppid
    kill = kill or os.kill
    if direct_parent and getppid() != parent_pid:
        return False
    try:
        kill(parent_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


class ParentWatchdog:
    def __init__(self, parent_pid: int | None):
        self.parent_pid = parent_pid
        self._handle = None
        self._kernel32 = None
        self._parent_dead = False
        self._direct_parent = False
        if parent_pid and parent_pid > 0:
            if sys.platform == "win32":
                import ctypes.wintypes

                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.OpenProcess.argtypes = [
                    ctypes.wintypes.DWORD,
                    ctypes.wintypes.BOOL,
                    ctypes.wintypes.DWORD,
                ]
                k32.OpenProcess.restype = ctypes.wintypes.HANDLE
                k32.WaitForSingleObject.argtypes = [
                    ctypes.wintypes.HANDLE,
                    ctypes.wintypes.DWORD,
                ]
                k32.WaitForSingleObject.restype = ctypes.wintypes.DWORD
                k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
                k32.CloseHandle.restype = ctypes.wintypes.BOOL
                h = k32.OpenProcess(SYNCHRONIZE_ACCESS, False, int(parent_pid))
                if h:
                    self._kernel32 = k32
                    self._handle = h
                else:
                    # ERROR_INVALID_PARAMETER (87) means the parent PID no longer exists.
                    if ctypes.get_last_error() == 87:
                        self._parent_dead = True
            else:
                self._direct_parent = os.getppid() == parent_pid

    def parent_alive(self) -> bool:
        if self._parent_dead:
            return False
        if sys.platform == "win32":
            if not self._handle or not self._kernel32:
                return True
            return self._kernel32.WaitForSingleObject(self._handle, 0) == WAIT_TIMEOUT
        if not self.parent_pid or self.parent_pid <= 0:
            return True
        return _posix_parent_alive(self.parent_pid, self._direct_parent)

    def close(self):
        if self._handle and self._kernel32:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None

class BridgeRequestHandler(socketserver.BaseRequestHandler):
    def _send_json(self, payload: dict):
        try:
            data = (json.dumps(to_json_safe(payload), allow_nan=False) + "\n").encode("utf-8")
        except (TypeError, ValueError):
            fallback_id = to_json_safe(payload.get("id")) if isinstance(payload, dict) else None
            fallback = _err(fallback_id, "INTERNAL_ERROR", "Response contained non-finite or non-serializable values")
            data = (json.dumps(fallback, allow_nan=False) + "\n").encode("utf-8")
        with self._send_lock:
            self.request.sendall(data)

    def handle(self):
        bridge: BlenderMCPBridge = self.server.bridge
        if not bridge._conn_sem.acquire(blocking=False):
            return
        self._send_lock = threading.Lock()
        try:
            self.request.settimeout(HELLO_TIMEOUT_S)
            reader = _BufferedSocketLines(self.request)
            deadline = time.monotonic() + HELLO_TIMEOUT_S
            hello_msg = None
            while hello_msg is None:
                try:
                    raw_hello = reader.readline(HELLO_MAX_BYTES, deadline=deadline)
                except (BridgeError, OSError):
                    return
                if raw_hello is None:
                    return
                try:
                    hello_msg = json.loads(
                        raw_hello.decode("utf-8"),
                        parse_constant=_reject_json_constant,
                        parse_float=_parse_finite_float,
                    )
                except BridgeError as be:
                    try:
                        self._send_json(_err(None, be.code, be.message))
                    except OSError:
                        return
                    continue
                except Exception:
                    return
            if not isinstance(hello_msg, dict) or hello_msg.get("command") != "hello":
                return
            params = hello_msg.get("params")
            tok = params.get("token") if isinstance(params, dict) else None
            if not isinstance(tok, str) or not hmac.compare_digest(tok, bridge.token):
                try:
                    self._send_json(_err(hello_msg.get("id", "hello"), "UNAUTHORIZED", "Invalid session token"))
                except OSError:
                    pass
                return

            self.request.settimeout(300.0)
            self._send_json(_ok(hello_msg.get("id", "hello"), bridge.hello_payload()))

            while not bridge.stop_requested:
                try:
                    raw_line = reader.readline(MAX_LINE_BYTES)
                except BridgeError as be:
                    self._send_json(_err(None, be.code, be.message))
                    break
                except OSError:
                    break
                if raw_line is None:
                    break
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    req = json.loads(
                        raw_line.decode("utf-8"),
                        parse_constant=_reject_json_constant,
                        parse_float=_parse_finite_float,
                    )
                except BridgeError as be:
                    self._send_json(_err(None, be.code, be.message))
                    continue
                except Exception as exc:
                    self._send_json(_err(None, "INVALID_PARAMS", f"Invalid JSON: {exc}"))
                    continue
                if not isinstance(req, dict):
                    self._send_json(_err(None, "INVALID_PARAMS", "Request must be a JSON object"))
                    continue
                resp = bridge.handle_authenticated_request(req)
                self._send_json(resp)
        finally:
            try:
                self.request.close()
            except OSError:
                pass
            bridge._conn_sem.release()

class HardenedTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = sys.platform != "win32"
    daemon_threads = True

    def __init__(self, server_address, handler_cls, bridge):
        self.bridge = bridge
        super().__init__(server_address, handler_cls, bind_and_activate=False)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        last_err = None
        for attempt in range(5):
            try:
                self.server_bind()
                self.server_activate()
                last_err = None
                break
            except OSError as exc:
                last_err = exc
                time.sleep(0.15 * (attempt + 1))
        if last_err is not None:
            raise last_err

class BlenderMCPBridge:
    def __init__(self, host: str, port: int, token: str, mode: str, parent_pid: int | None):
        self.host = host
        self.requested_port = int(port)
        self.port = int(port)
        self.token = token
        self.mode = mode
        self._stop_requested = False
        self._wake_event = threading.Event()
        self._lock = threading.Lock()
        self._conn_sem = threading.Semaphore(MAX_CONNS)
        self._sync_queue: queue.Queue = queue.Queue()
        self._active_sync_cmd = None
        self._last_completed_id = None
        self._active_job = None
        self._last_finished_job = None
        self._job_seq = itertools.count(1)
        self._watchdog = ParentWatchdog(parent_pid)
        self._server: HardenedTCPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._timer_registered = False
        self._instance_path: Path | None = None

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    def _tag_gui_redraw(self):
        if bpy.app.background:
            return
        try:
            for wm in bpy.data.window_managers:
                for win in wm.windows:
                    screen = getattr(win, "screen", None)
                    if screen is None:
                        continue
                    for area in screen.areas:
                        if area.type == "VIEW_3D":
                            try:
                                area.tag_redraw()
                            except Exception:
                                pass
        except Exception:
            pass

    def start(self):
        self._server = HardenedTCPServer((self.host, self.requested_port), BridgeRequestHandler, self)
        self.port = int(self._server.server_address[1])
        self._instance_path = write_instance_json_atomic(self.port, self.token, os.getpid())
        self._server_thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._server_thread.start()
        self.ensure_load_post_registered()
        if not bpy.app.background and not self._timer_registered:
            bpy.app.timers.register(self._gui_timer_tick, persistent=True)
            self._timer_registered = True
        self._tag_gui_redraw()

    def ensure_load_post_registered(self):
        if _on_load_post not in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.append(_on_load_post)

    def _gui_timer_tick(self):
        if self.stop_requested or not self._watchdog.parent_alive():
            self.shutdown()
            return None
        self.pump(25.0)
        return 0.005

    def snapshot_state(self) -> dict:
        with self._lock:
            job_view = None
            if self._active_job is not None:
                job_view = {
                    "job_id": self._active_job["job_id"],
                    "kind": self._active_job["kind"],
                    "status": self._active_job["status"],
                    "started_ms": self._active_job["started_ms"],
                    "cancel_requested": self._active_job["cancel_requested"],
                    "owner_request_id": self._active_job.get("owner_request_id"),
                    "progress": copy.deepcopy(self._active_job.get("progress", {})),
                    "result": copy.deepcopy(self._active_job.get("public_result")),
                }
            return {
                "protocol_version": 1,
                "blender_version": bpy.app.version_string,
                "pid": os.getpid(),
                "mode": self.mode,
                "port": self.port,
                "active_sync_cmd": dict(self._active_sync_cmd) if self._active_sync_cmd else None,
                "last_completed_id": self._last_completed_id,
                "active_job": job_view,
                "last_finished_job": copy.deepcopy(self._last_finished_job),
            }

    def hello_payload(self) -> dict:
        return self.snapshot_state()

    def is_job_active(self) -> bool:
        with self._lock:
            return self._active_job is not None

    def request_stop(self):
        with self._lock:
            self._stop_requested = True
        self._wake_event.set()

    def stop(self):
        self.request_stop()

    def _has_queued_work(self) -> bool:
        return not self._sync_queue.empty()

    def wait_for_work(self, timeout_s: float = 0.05) -> None:
        if self.stop_requested or self.is_job_active() or self._has_queued_work():
            return
        self._wake_event.clear()
        if self.stop_requested or self.is_job_active() or self._has_queued_work():
            return
        self._wake_event.wait(timeout=timeout_s)

    def handle_authenticated_request(self, req: dict) -> dict:
        req_id = req.get("id")
        cmd = req.get("command", "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if cmd == "ping":
            return _ok(req_id, {"pong": True})
        if cmd == "status":
            return _ok(req_id, self.snapshot_state())
        if cmd == "shutdown":
            self.request_stop()
            return _ok(req_id, {"stopping": True})

        effective_job_cmd = None
        if cmd in ("job_status", "job_cancel", "job_force_release"):
            effective_job_cmd = cmd
        elif cmd == "render_capture" and params.get("mode") in (
            "job_status",
            "job_cancel",
            "job_force_release",
        ):
            effective_job_cmd = params.get("mode")

        if effective_job_cmd == "job_status":
            snap = self.snapshot_state()
            raw_jid = params.get("job_id")
            req_jid = None
            if raw_jid is not None and raw_jid != "":
                try:
                    req_jid = _optional_request_id(raw_jid, "job_id")
                except BridgeError as be:
                    return _err(req_id, be.code, be.message, be.details)
            active = snap["active_job"]
            finished = snap["last_finished_job"]
            if req_jid is not None:
                if active is not None and active.get("job_id") == req_jid:
                    return _ok(req_id, active)
                if finished is not None and finished.get("job_id") == req_jid:
                    return _ok(req_id, finished)
                return _ok(
                    req_id,
                    {
                        "status": "not_found",
                        "job_id": req_jid,
                        "active_job_id": active["job_id"] if active else None,
                    },
                )
            return _ok(req_id, active or finished or {"status": "idle"})

        if effective_job_cmd == "job_cancel":
            # K5: ownership comes ONLY from explicit owner_request_id / job_id. `_mcp_request_id` (injected by the Rust
            # server into every render_capture call, including a user's own job_cancel) is deliberately not read here.
            try:
                want_owner = _optional_request_id(params.get("owner_request_id"), "owner_request_id")
                want_job = _optional_request_id(params.get("job_id"), "job_id")
            except BridgeError as be:
                return _err(req_id, be.code, be.message, be.details)
            with self._lock:
                job = self._active_job
                if job is None:
                    return _ok(req_id, {"cancelled": False, "reason": "no_active_job"})
                reason = None
                if want_owner is not None and want_owner != job.get("owner_request_id"):
                    reason = "not_owner"
                elif want_job is not None and want_job != job["job_id"]:
                    reason = "job_id_mismatch"
                if reason is not None:
                    return _ok(req_id, {"cancelled": False, "reason": reason, "active_job_id": job["job_id"]})
                job["cancel_requested"] = True
                self._wake_event.set()
                return _ok(req_id, {"cancel_requested": True, "job_id": job["job_id"], "active_job_still_locked": True})

        if effective_job_cmd == "job_force_release":
            try:
                force_now = _opt_bool(params, "force", False)
                ttl_s = _finite_number(params.get("ttl_seconds", 30.0), "ttl_seconds", 0.0)
            except BridgeError as be:
                return _err(req_id, be.code, be.message, be.details)
            with self._lock:
                if self._active_job is None:
                    return _ok(req_id, {"released": False, "reason": "idle"})
                elapsed_s = (time.time() * 1000.0 - self._active_job["started_ms"]) / 1000.0
                if not force_now and elapsed_s < ttl_s:
                    return _err(req_id, "BUSY_JOB", f"Job TTL not reached ({elapsed_s:.1f}s < {ttl_s:.1f}s)")
                self._active_job["cancel_requested"] = True
                self._active_job["force_release"] = True
                self._wake_event.set()
                return _ok(req_id, {"force_release_flagged": True})

        done_ev = threading.Event()
        result_box = {}
        with self._lock:
            if self._stop_requested:
                return _err(req_id, "INTERNAL_ERROR", "Bridge is shutting down")
            if self._active_job is not None:
                return _err(req_id, "BUSY_JOB", f"Rejecting '{cmd}' while background job is active")
            self._sync_queue.put((req_id, cmd, params, done_ev, result_box))
        self._wake_event.set()
        done_ev.wait()
        return result_box.get("response", _err(req_id, "INTERNAL_ERROR", "Empty response box"))

    def start_test_job(self, kind: str, state: dict, tick_fn, owner_request_id: str | None = None):
        with self._lock:
            if self._active_job is not None:
                raise BridgeError("BUSY_JOB", "A job is already active")
            snap = SceneStateSnapshot()
            snap.capture()
            now_ms = int(time.time() * 1000)
            self._active_job = {
                "job_id": f"job_{now_ms}_{next(self._job_seq)}",  # C09: process-unique even within one millisecond
                "kind": kind,
                "status": "running",
                "started_ms": now_ms,
                "cancel_requested": False,
                "force_release": False,
                "owner_request_id": owner_request_id,
                "finalized": False,
                "state": state,
                "tick_fn": tick_fn,
                "snapshot": snap,
                "progress": {},
                "public_result": None,
            }
            return self._active_job["job_id"]

    def _finalize_job(self, job: dict, status: str, reason: str | None = None) -> None:
        if job.get("finalized"):
            return
        job["finalized"] = True
        job["status"] = status
        restore_error = None
        try:
            job["snapshot"].restore()
        except Exception as exc:
            restore_error = str(exc)
        finally:
            with self._lock:
                self._last_finished_job = {
                    "job_id": job["job_id"],
                    "kind": job["kind"],
                    "status": status,
                    "reason": reason,
                    "progress": copy.deepcopy(job.get("progress", {})),
                    "result": copy.deepcopy(job.get("public_result")),
                    "finished_ms": int(time.time() * 1000),
                    "restore_error": restore_error,
                }
                if self._active_job is job:
                    self._active_job = None

    def _step_active_job(self):
        with self._lock:
            job = self._active_job
        if job is None:
            return

        if job["cancel_requested"]:
            self._finalize_job(job, "cancelled", reason="force_release" if job.get("force_release") else "cancel_requested")
            return
        try:
            finished = bool(job["tick_fn"](job["state"]))
            progress_snap = copy.deepcopy(job["state"].get("progress", {}))
            result_snap = (
                copy.deepcopy(job["state"]["public_result"])
                if "public_result" in job["state"] and job["state"]["public_result"] is not None
                else None
            )
            with self._lock:
                job["progress"] = progress_snap
                if result_snap is not None:
                    job["public_result"] = result_snap
        except Exception as exc:
            with self._lock:
                job["public_result"] = {"error": str(exc)}
            self._finalize_job(job, "failed", reason="error")
            return
        if finished:
            self._finalize_job(job, "completed")

    def pump(self, budget_ms: float = 50.0):
        start_t = time.monotonic()
        while (time.monotonic() - start_t) * 1000.0 <= budget_ms:
            try:
                req_id, cmd, params, done_ev, box = self._sync_queue.get_nowait()
            except queue.Empty:
                break

            with self._lock:
                self._active_sync_cmd = {
                    "id": req_id,
                    "command": cmd,
                    "started_ms": int(time.time() * 1000),
                }

            try:
                if self.is_job_active():
                    raise BridgeError("BUSY_JOB", f"Rejecting '{cmd}' while job is active")
                res = self._dispatch_main(cmd, params)
                box["response"] = _ok(req_id, to_json_safe(res))
            except BridgeError as be:
                box["response"] = _err(req_id, be.code, be.message, be.details)
            except Exception as exc:
                box["response"] = _err(req_id, "EXECUTION_ERROR", str(exc), traceback.format_exc())
            finally:
                with self._lock:
                    self._last_completed_id = req_id
                    self._active_sync_cmd = None
                done_ev.set()

        self._step_active_job()

    _MAIN_HANDLERS = {
        "scene_read": handle_scene_read,
        "scene_manage": handle_scene_manage,
        "object_create": handle_object_create,
        "object_read": handle_object_read,
        "object_update": handle_object_update,
        "object_delete": handle_object_delete,
        "collection_crud": handle_collection_crud,
        "material_crud": handle_material_crud,
        "modifier_crud": handle_modifier_crud,
        "armature_pose": handle_armature_pose,
        "camera_timeline": handle_camera_timeline,
        "render_capture": handle_render_capture,
        "vse_edit": handle_vse_edit,
        "execute_bpy": handle_execute_bpy,
    }

    def _dispatch_main(self, cmd: str, params: dict):
        handler = self._MAIN_HANDLERS.get(cmd)
        if handler is None:
            raise BridgeError("NOT_FOUND", f"Unknown bridge command '{cmd}'")
        return handler(self, params)

    def _drain_sync_queue(self):
        while True:
            try:
                req_id, _cmd, _params, done_ev, box = self._sync_queue.get_nowait()
            except queue.Empty:
                break
            if "response" not in box:
                box["response"] = _err(req_id, "INTERNAL_ERROR", "Bridge is shutting down")
            done_ev.set()

    def _close_server(self):
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass

    def shutdown(self):
        self.request_stop()
        self._drain_sync_queue()
        if threading.current_thread() is not threading.main_thread():
            self._close_server()
            self._drain_sync_queue()
            return
        try:
            with self._lock:
                job = self._active_job
            if job is not None:
                self._finalize_job(job, "cancelled", reason="shutdown")
        finally:
            self._drain_sync_queue()
            self._close_server()
            self._drain_sync_queue()
            if self._timer_registered or bpy.app.timers.is_registered(self._gui_timer_tick):
                try:
                    bpy.app.timers.unregister(self._gui_timer_tick)
                except Exception:
                    pass
                self._timer_registered = False
            self._watchdog.close()
            holder = _holder()
            if getattr(holder, "instance", None) is self:
                holder.instance = None
            self._tag_gui_redraw()

@bpy.app.handlers.persistent
def _on_load_post(_dummy):
    inst = get_singleton()
    if inst is not None and not bpy.app.background:
        if not bpy.app.timers.is_registered(inst._gui_timer_tick):
            bpy.app.timers.register(inst._gui_timer_tick, persistent=True)
            inst._timer_registered = True

def _holder():
    mod = sys.modules.get(SINGLETON_MOD_KEY)
    if mod is None:
        mod = types.ModuleType(SINGLETON_MOD_KEY)
        mod.instance = None
        sys.modules[SINGLETON_MOD_KEY] = mod
    return mod

def get_singleton() -> BlenderMCPBridge | None:
    return getattr(_holder(), "instance", None)

def start_bridge(
    host: str = "127.0.0.1",
    port: int = 19876,
    token: str | None = None,
    parent_pid: int | None = None,
    background_loop: bool = False,
) -> BlenderMCPBridge:
    existing = get_singleton()
    if existing is not None and not existing.stop_requested:
        return existing

    tok = token or os.environ.get("BLENDER_MCP_TOKEN") or secrets.token_hex(32)
    mode = "headless" if bpy.app.background else "gui"
    bridge = BlenderMCPBridge(host=host, port=port, token=tok, mode=mode, parent_pid=parent_pid)
    try:
        bridge.start()
    except BaseException:
        try:
            bridge.shutdown()
        except Exception:
            pass
        if getattr(_holder(), "instance", None) is bridge:
            _holder().instance = None
        raise
    _holder().instance = bridge

    if background_loop and bpy.app.background:
        try:
            while not bridge.stop_requested and bridge._watchdog.parent_alive():
                bridge.pump(50.0)
                bridge.wait_for_work(0.05)
        finally:
            bridge.shutdown()
            if getattr(_holder(), "instance", None) is bridge:
                _holder().instance = None
    return bridge

def shutdown_singleton():
    inst = get_singleton()
    if inst is None:
        return
    inst.shutdown()  # on the main thread this also clears the holder; elsewhere it only stops the server (K18)
    if threading.current_thread() is threading.main_thread() and getattr(_holder(), "instance", None) is inst:
        _holder().instance = None
