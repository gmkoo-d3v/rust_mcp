"""Fault injection for the Python bridge transport, VSE publish rollback, and job finalize.

Run: blender.exe --background --factory-startup --python python/tests/test_fault_injection.py
"""
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 30.0) -> dict:
    holder = {}
    err_holder = {}
    ev = threading.Event()

    def _client():
        try:
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                f = sock.makefile("r", encoding="utf-8")
                sock.sendall(
                    (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
                )
                f.readline()
                sock.sendall((json.dumps({"id": "c1", "command": cmd, "params": params}) + "\n").encode("utf-8"))
                holder["resp"] = json.loads(f.readline())
        except Exception as exc:
            err_holder["exc"] = exc
        finally:
            ev.set()

    t = threading.Thread(target=_client, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    while not ev.is_set() and time.monotonic() < deadline:
        bridge.pump(25.0)
        time.sleep(0.005)
    t.join(timeout=1.0)
    if "exc" in err_holder:
        raise err_holder["exc"]
    if "resp" not in holder:
        raise TimeoutError(f"Timed out waiting for {cmd}")
    return holder["resp"]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_hashes(root: Path) -> dict:
    return {
        str(p.relative_to(root)): sha256(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and not any(part.startswith(".vse_old_outputs_") for part in p.parts)
    }


class FaultInjectionBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_fault_"))
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bmb.shutdown_singleton()
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestTransportFaults(FaultInjectionBase):
    def test_fragmented_client_frames_one_byte_at_a_time(self):
        holder = {}
        err_holder = {}
        ev = threading.Event()

        def _client():
            try:
                with socket.create_connection(("127.0.0.1", self.bridge.port), timeout=20.0) as sock:
                    sock.settimeout(20.0)
                    f = sock.makefile("r", encoding="utf-8")
                    hello = (json.dumps({"id": "h", "command": "hello", "params": {"token": self.bridge.token}}) + "\n").encode("utf-8")
                    for b in hello:
                        sock.sendall(bytes([b]))
                        time.sleep(0.0005)
                    hello_resp = json.loads(f.readline())
                    req = (
                        json.dumps({"id": "frag", "command": "scene_read", "params": {"include_objects": False}}) + "\n"
                    ).encode("utf-8")
                    for b in req:
                        sock.sendall(bytes([b]))
                        time.sleep(0.0005)
                    holder["hello"] = hello_resp
                    holder["resp"] = json.loads(f.readline())
            except Exception as exc:
                err_holder["exc"] = exc
            finally:
                ev.set()

        t = threading.Thread(target=_client, daemon=True)
        t.start()
        deadline = time.monotonic() + 20.0
        while not ev.is_set() and time.monotonic() < deadline:
            self.bridge.pump(20.0)
            time.sleep(0.002)
        t.join(timeout=1.0)
        if "exc" in err_holder:
            raise err_holder["exc"]
        self.assertTrue(holder["hello"]["ok"], holder["hello"])
        self.assertTrue(holder["resp"]["ok"], holder["resp"])
        self.assertIn("name", holder["resp"]["result"])

    def test_slow_loris_handshake_deadline_closes_connection(self):
        orig_timeout = bmb.HELLO_TIMEOUT_S
        bmb.HELLO_TIMEOUT_S = 0.2
        try:
            start = time.monotonic()
            with socket.create_connection(("127.0.0.1", self.bridge.port), timeout=3.0) as sock:
                sock.settimeout(3.0)
                partial = b'{"id":"slow","command":"hello","params":{"token":"'
                sock.sendall(partial)
                # Trickle bytes beyond the 0.2s deadline; server must close without responding.
                for _ in range(12):
                    try:
                        sock.sendall(b"x")
                    except OSError:
                        break
                    time.sleep(0.04)
                try:
                    data = sock.recv(1024)
                except (ConnectionResetError, ConnectionAbortedError):
                    data = b""
                except socket.timeout:
                    self.fail("slow-loris handshake connection was not closed at the deadline")
            elapsed = time.monotonic() - start
            self.assertEqual(data, b"", "slow-loris handshake must not receive a response")
            self.assertGreaterEqual(elapsed, 0.15, "handshake closed before the deadline")

            # The bridge still accepts a normal hello afterwards.
            resp = rpc_call(self.bridge, "scene_read", {"include_objects": False})
            self.assertTrue(resp["ok"], resp)
        finally:
            bmb.HELLO_TIMEOUT_S = orig_timeout


class TestVsePublishFaults(FaultInjectionBase):
    def _fixtures(self, tag):
        root = self.tmp / tag
        out = root / "out"
        temp = root / "temp"
        (out / "frames").mkdir(parents=True, exist_ok=True)
        (temp / "frames").mkdir(parents=True, exist_ok=True)
        for i in range(1, 3):
            (out / "frames" / f"frame_{i:04d}.png").write_bytes(f"old-{i}".encode())
        for i in range(1, 4):
            (temp / "frames" / f"frame_{i:04d}.png").write_bytes(f"new-{i}".encode())
        (out / "audio_mix.wav").write_bytes(b"old-wav")
        (out / "vse_edit.mp4").write_bytes(b"old-mp4")
        (temp / "audio_mix.wav").write_bytes(b"new-wav")
        (temp / "vse_edit.mp4").write_bytes(b"new-mp4")
        return out, temp

    def test_os_replace_permission_error_preserves_and_restores_previous_outputs(self):
        out, temp = self._fixtures("replace_fail")
        before = tree_hashes(out)
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(src) == temp / "audio_mix.wav" and Path(dst) == out / "audio_mix.wav":
                raise PermissionError("injected os.replace failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=failing_replace):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb._vse_commit_render_outputs(out, temp, True, True)
        details = ctx.exception.details or {}
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        self.assertEqual(details.get("stage"), "commit")
        self.assertEqual(details.get("failed_stage"), "audio")
        self.assertFalse(details.get("outputs_written"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertEqual(details.get("leftover_outputs"), [])
        self.assertEqual(tree_hashes(out), before)
        self.assertFalse((out / "frames" / "frame_0003.png").exists())
        self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_cleanup_os_remove_failure_populates_leftover_and_reports_written(self):
        out, temp = self._fixtures("cleanup_fail")
        leftover = out / "frames" / "frame_0003.png"
        real_replace = os.replace
        real_unlink = os.unlink
        real_remove = os.remove

        def failing_replace(src, dst):
            if Path(src) == temp / "audio_mix.wav" and Path(dst) == out / "audio_mix.wav":
                raise PermissionError("injected publish failure")
            return real_replace(src, dst)

        def failing_unlink(path, *args, **kwargs):
            if Path(path) == leftover:
                raise PermissionError("injected cleanup failure")
            return real_unlink(path, *args, **kwargs)

        def failing_remove(path, *args, **kwargs):
            if Path(path) == leftover:
                raise PermissionError("injected cleanup failure")
            return real_remove(path, *args, **kwargs)

        with mock.patch("os.replace", side_effect=failing_replace), mock.patch(
            "os.unlink", side_effect=failing_unlink
        ), mock.patch("os.remove", side_effect=failing_remove):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb._vse_commit_render_outputs(out, temp, True, True)
        details = ctx.exception.details or {}
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        self.assertTrue(details.get("outputs_written"))
        self.assertTrue(details.get("outputs_from_this_call"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertTrue(leftover.exists(), "cleanup failure must leave the new output on disk")
        self.assertEqual(leftover.read_bytes(), b"new-3")
        self.assertIn(str(leftover), details.get("leftover_outputs") or [])
        self.assertEqual((out / "frames" / "frame_0001.png").read_bytes(), b"old-1")
        self.assertEqual((out / "frames" / "frame_0002.png").read_bytes(), b"old-2")
        self.assertEqual((out / "audio_mix.wav").read_bytes(), b"old-wav")
        self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])


class TestJobFinalizeFaults(FaultInjectionBase):
    def test_snapshot_restore_exception_is_recorded_in_job_status(self):
        bmb.handle_object_create(None, {"kind": "CAMERA", "name": "Cam", "location": [0.0, -5.0, 1.5]})
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        bpy.context.scene.camera = bpy.data.objects["Cam"]
        bpy.context.scene.render.engine = "BLENDER_WORKBENCH"
        bpy.context.scene.render.resolution_x = 160
        bpy.context.scene.render.resolution_y = 90
        bpy.context.scene.render.resolution_percentage = 100

        with mock.patch.object(
            bmb.SceneStateSnapshot, "restore", side_effect=RuntimeError("injected snapshot restore failure")
        ):
            start = rpc_call(
                self.bridge,
                "render_capture",
                {
                    "mode": "sequence",
                    "camera_name": "Cam",
                    "engine": "BLENDER_WORKBENCH",
                    "frame_start": 1,
                    "frame_end": 1,
                    "passes": ["beauty"],
                    "output_dir": str(self.tmp / "seq"),
                },
            )
            self.assertTrue(start["ok"], start)
            job_id = start["result"]["job_id"]
            deadline = time.monotonic() + 30.0
            final = None
            while time.monotonic() < deadline:
                st = rpc_call(self.bridge, "render_capture", {"mode": "job_status"})
                self.assertTrue(st["ok"], st)
                payload = st["result"]
                if payload.get("status") in ("completed", "failed", "cancelled"):
                    final = payload
                    break
            self.assertIsNotNone(final, "job did not terminate")
        self.assertEqual(final["job_id"], job_id)
        self.assertEqual(final["status"], "completed")
        self.assertIn("injected snapshot restore failure", final.get("restore_error") or "")
        # The bridge remains usable and the job lock is released.
        again = rpc_call(self.bridge, "render_capture", {"mode": "job_status"})
        self.assertTrue(again["ok"], again)
        self.assertIn("injected snapshot restore failure", again["result"].get("restore_error") or "")
        scene = rpc_call(self.bridge, "scene_read", {"include_objects": False})
        self.assertTrue(scene["ok"], scene)

class TestWave4ShutdownDrain(FaultInjectionBase):
    def test_shutdown_drains_queued_sync_request_and_wakes_client(self):
        bridge = self.bridge
        port = bridge.port

        def connect():
            sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
            sock.settimeout(5.0)
            f = sock.makefile("r", encoding="utf-8", errors="replace")
            sock.sendall(
                (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
            )
            self.assertTrue(json.loads(f.readline())["ok"])
            return sock, f

        sock_a, f_a = connect()
        sock_a.sendall((json.dumps({"id": "a1", "command": "scene_read", "params": {}}) + "\n").encode("utf-8"))
        deadline = time.monotonic() + 2.0
        while bridge._sync_queue.empty() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(bridge._sync_queue.empty(), "queued sync request did not reach bridge queue")

        sock_b, f_b = connect()
        sock_b.sendall((json.dumps({"id": "b1", "command": "shutdown", "params": {}}) + "\n").encode("utf-8"))
        resp_b = json.loads(f_b.readline())
        self.assertTrue(resp_b["ok"], resp_b)
        self.assertTrue(resp_b["result"]["stopping"])

        bridge.shutdown()
        sock_a.settimeout(1.0)
        line_a = f_a.readline()
        self.assertTrue(line_a, "queued client A got no response after shutdown drain")
        resp_a = json.loads(line_a)
        self.assertFalse(resp_a["ok"])
        self.assertEqual(resp_a["id"], "a1")
        self.assertEqual(resp_a["error"]["code"], "INTERNAL_ERROR")
        self.assertTrue(bridge._sync_queue.empty())
        sock_a.close()
        sock_b.close()


class TestWave5ShutdownRace(FaultInjectionBase):
    def test_shutdown_race_never_strands_handler_between_check_and_enqueue(self):
        bridge = self.bridge
        checked = threading.Event()
        release = threading.Event()

        def hooked_job_check():
            checked.set()
            release.wait(2.0)
            return False

        bridge.is_job_active = hooked_job_check
        result = {}

        def _req():
            result["resp"] = bridge.handle_authenticated_request(
                {"id": "race1", "command": "scene_read", "params": {"include_objects": False}}
            )

        t = threading.Thread(target=_req, daemon=True)
        t.start()
        if checked.wait(timeout=0.3):
            bridge.shutdown()
            release.set()
        else:
            deadline = time.monotonic() + 1.0
            while bridge._sync_queue.empty() and time.monotonic() < deadline:
                time.sleep(0.005)
            bridge.shutdown()
        t.join(timeout=2.0)
        self.assertFalse(t.is_alive(), "handle_authenticated_request hung after shutdown race")
        self.assertIn("resp", result, "handler produced no response")
        self.assertFalse(result["resp"]["ok"], result)
        self.assertEqual(result["resp"]["error"]["code"], "INTERNAL_ERROR", result)
        self.assertTrue(bridge._sync_queue.empty())

    def test_shutdown_race_concurrent_clients_never_hang(self):
        bridge = self.bridge
        port = bridge.port
        token = bridge.token
        stop_hammer = threading.Event()
        outcomes = []
        outcomes_lock = threading.Lock()
        client_ready = threading.Barrier(8)

        def _client(idx):
            saw_response = False
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
                    sock.settimeout(1.5)
                    f = sock.makefile("r", encoding="utf-8", errors="replace")
                    sock.sendall(
                        (json.dumps({"id": "h", "command": "hello", "params": {"token": token}}) + "\n").encode("utf-8")
                    )
                    hello = json.loads(f.readline())
                    if not hello.get("ok"):
                        with outcomes_lock:
                            outcomes.append(("hello_rejected", idx))
                        return
                    try:
                        client_ready.wait(timeout=3.0)
                    except threading.BrokenBarrierError:
                        pass
                    n = 0
                    while not stop_hammer.is_set() and n < 100:
                        sock.sendall(
                            (json.dumps({"id": f"c{idx}_{n}", "command": "scene_read", "params": {"include_objects": False}}) + "\n").encode("utf-8")
                        )
                        line = f.readline()
                        if not line:
                            break
                        resp = json.loads(line)
                        saw_response = True
                        if not resp.get("ok") and resp.get("error", {}).get("code") != "INTERNAL_ERROR":
                            with outcomes_lock:
                                outcomes.append(("bad_response", idx, resp))
                            return
                        n += 1
                    with outcomes_lock:
                        outcomes.append(("done", idx, saw_response))
            except socket.timeout:
                with outcomes_lock:
                    outcomes.append(("hung", idx))
            except (OSError, json.JSONDecodeError) as exc:
                with outcomes_lock:
                    outcomes.append(("closed", idx, type(exc).__name__))

        threads = [threading.Thread(target=_client, args=(i,), daemon=True) for i in range(8)]
        for t in threads:
            t.start()
        started = time.monotonic()
        while time.monotonic() - started < 0.15:
            bridge.pump(10.0)
            time.sleep(0.001)
        bridge.shutdown()
        stop_hammer.set()
        for t in threads:
            t.join(timeout=3.0)
        self.assertEqual([t for t in threads if t.is_alive()], [], "client thread(s) hung during shutdown race")
        self.assertTrue(bridge._sync_queue.empty(), "sync queue not drained after shutdown")
        hung = [o for o in outcomes if o[0] == "hung"]
        bad = [o for o in outcomes if o[0] in ("bad_response", "hello_rejected")]
        self.assertEqual(hung, [], f"client threads timed out waiting for responses: {outcomes}")
        self.assertEqual(bad, [], f"invalid responses during shutdown race: {outcomes}")
        self.assertEqual(len(outcomes), 8, outcomes)



if __name__ == "__main__":
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite(
        [
            loader.loadTestsFromTestCase(TestTransportFaults),
            loader.loadTestsFromTestCase(TestVsePublishFaults),
            loader.loadTestsFromTestCase(TestJobFinalizeFaults),
            loader.loadTestsFromTestCase(TestWave4ShutdownDrain),
            loader.loadTestsFromTestCase(TestWave5ShutdownRace),
        ]
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
