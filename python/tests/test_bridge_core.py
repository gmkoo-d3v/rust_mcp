import json
import os
import select
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def tcp_exchange(port: int, lines: list[str], timeout: float = 3.0) -> list[str]:
    """Send ``lines`` and return exactly one response line per request.

    A closed connection (EOF before every response arrived) or a timeout is a
    test failure: neither may be mistaken for "no response expected".
    """
    out = []
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        f = sock.makefile("r", encoding="utf-8", errors="replace")
        for line in lines:
            sock.sendall((line + "\n").encode("utf-8"))
        for i in range(len(lines)):
            try:
                resp = f.readline()
            except socket.timeout as exc:
                raise AssertionError(
                    f"timed out waiting for response {i + 1}/{len(lines)} (got {out!r})"
                ) from exc
            if not resp:
                raise AssertionError(
                    f"connection closed after {len(out)}/{len(lines)} responses (got {out!r})"
                )
            out.append(resp.strip())
    return out


class _ChunkConn:
    def __init__(self, chunks):
        self.chunks = [bytes(c) for c in chunks]

    def recv(self, n):
        if not self.chunks:
            return b""
        chunk = self.chunks[0]
        if len(chunk) > n:
            self.chunks[0] = chunk[n:]
            return chunk[:n]
        return self.chunks.pop(0)

    def settimeout(self, timeout):
        pass


class TestBridgeCore(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = tempfile.mkdtemp(prefix="bmb_core_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hello_rejects_http_and_bad_token_and_oversized(self):
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        port = bridge.port
        token = bridge.token

        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            data = sock.recv(1024)
            self.assertEqual(data, b"")

        # Wrong token: exactly one UNAUTHORIZED line, then the server must close.
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall(
                (
                    json.dumps({"id": "h1", "command": "hello", "params": {"token": "wrong"}})
                    + "\n"
                ).encode("utf-8")
            )
            f = sock.makefile("rb")
            first = f.readline()
            self.assertTrue(first, "bad token must be answered with one UNAUTHORIZED line")
            parsed = json.loads(first.decode("utf-8"))
            self.assertFalse(parsed["ok"])
            self.assertEqual(parsed["error"]["code"], "UNAUTHORIZED")
            try:
                tail = sock.recv(1024)
            except socket.timeout:
                self.fail("server kept the connection open after UNAUTHORIZED")
            except (ConnectionResetError, ConnectionAbortedError):
                tail = b""
            self.assertEqual(tail, b"", "server must close after UNAUTHORIZED")

        oversized = json.dumps(
            {"id": "h2", "command": "hello", "params": {"token": "x" * 5000}}
        )
        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            sock.sendall((oversized + "\n").encode("utf-8"))
            data = sock.recv(1024)
            self.assertEqual(data, b"")

        ok_resps = tcp_exchange(
            port,
            [json.dumps({"id": "h3", "command": "hello", "params": {"token": token}})],
        )
        self.assertEqual(len(ok_resps), 1)
        hello = json.loads(ok_resps[0])
        self.assertTrue(hello["ok"])
        self.assertIn("5.2", hello["result"]["blender_version"])

    def test_strict_busy_job_blocks_bpy_reads_and_restores_state_on_cancel(self):
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        port = bridge.port
        token = bridge.token

        scene = bpy.context.scene
        cam_a = bpy.data.objects.new("CamA", bpy.data.cameras.new("CamA_Data"))
        cam_b = bpy.data.objects.new("CamB", bpy.data.cameras.new("CamB_Data"))
        scene.collection.objects.link(cam_a)
        scene.collection.objects.link(cam_b)
        scene.camera = cam_a
        scene.frame_set(1)
        scene.render.dither_intensity = 1.0
        scene.view_settings.view_transform = "AgX"
        scene.render.use_compositing = False
        scene.render.image_settings.media_type = "IMAGE"
        scene.render.image_settings.file_format = "PNG"

        def dummy_tick(job):
            sc = bpy.context.scene
            sc.frame_set(12)
            sc.camera = bpy.data.objects["CamB"]
            sc.render.dither_intensity = 0.0
            sc.view_settings.view_transform = "Standard"
            sc.render.use_compositing = True
            job["ticks"] += 1
            return job["ticks"] >= 10

        bridge.start_test_job("dummy_seq", {"ticks": 0}, dummy_tick)
        bridge.pump(50.0)

        for cmd, params in [
            ("scene_read", {}),
            ("object_read", {}),
            ("armature_pose", {"action": "project_joints_2d"}),
            ("execute_bpy", {"code": "result = 1"}),
        ]:
            resps = tcp_exchange(
                port,
                [
                    json.dumps({"id": "h", "command": "hello", "params": {"token": token}}),
                    json.dumps({"id": "c", "command": cmd, "params": params}),
                ],
            )
            self.assertEqual(len(resps), 2, f"no reply for {cmd}")
            body = json.loads(resps[1])
            self.assertFalse(body["ok"], f"{cmd} unexpectedly succeeded during active_job")
            self.assertEqual(body["error"]["code"], "BUSY_JOB")

        probe_resps = tcp_exchange(
            port,
            [
                json.dumps({"id": "h", "command": "hello", "params": {"token": token}}),
                json.dumps({"id": "p", "command": "ping", "params": {}}),
                json.dumps({"id": "s", "command": "status", "params": {}}),
                json.dumps({"id": "j", "command": "job_status", "params": {}}),
                json.dumps({"id": "x", "command": "job_cancel", "params": {}}),
            ],
        )
        self.assertEqual(len(probe_resps), 5)
        for raw in probe_resps[1:]:
            self.assertTrue(json.loads(raw)["ok"])

        # Before main thread pumps cleanup, active_job lock must still be held!
        snap = bridge.snapshot_state()
        self.assertIsNotNone(snap["active_job"])

        bridge.pump(50.0)
        snap_after = bridge.snapshot_state()
        self.assertIsNone(snap_after["active_job"])
        self.assertEqual(scene.frame_current, 1)
        self.assertEqual(scene.camera.name, "CamA")
        self.assertAlmostEqual(scene.render.dither_intensity, 1.0, places=5)
        self.assertEqual(scene.view_settings.view_transform, "AgX")
        self.assertFalse(scene.render.use_compositing)
        self.assertEqual(scene.render.image_settings.media_type, "IMAGE")

    def test_singleton_survives_open_and_new_scene(self):
        b1 = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        bpy.ops.wm.read_factory_settings(use_empty=True)
        b2 = bmb.get_singleton()
        self.assertIs(b1, b2)
        self.assertTrue(bmb._on_load_post in bpy.app.handlers.load_post)

    def test_new_scene_action_keeps_addon_enabled_and_bridge_alive(self):
        self.assertEqual(bpy.ops.preferences.addon_enable(module="blender_mcp_bridge"), {"FINISHED"})
        self.assertIn("blender_mcp_bridge", bpy.context.preferences.addons)
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        result = bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        self.assertTrue(result.get("new_scene"))
        self.assertIn("blender_mcp_bridge", bpy.context.preferences.addons)
        self.assertIs(bmb.get_singleton(), bridge)
        self.assertFalse(bridge.stop_requested)

    def test_hello_slow_loris_exceeding_2s_deadline_closes_socket(self):
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        full_hello = (
            json.dumps({"id": "slow", "command": "hello", "params": {"token": bridge.token}}) + "\n"
        ).encode("utf-8")
        c1, c2, c3 = full_hello[:20], full_hello[20:40], full_hello[40:]
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=4.0) as sock:
            sock.settimeout(4.0)
            started = time.monotonic()
            sock.sendall(c1)
            time.sleep(0.8)
            readable, _, _ = select.select([sock], [], [], 0)
            self.assertEqual(
                readable,
                [],
                "slow-loris socket closed or answered before the 2s handshake deadline",
            )
            sock.sendall(c2)
            time.sleep(0.4)
            readable, _, _ = select.select([sock], [], [], 0)
            self.assertEqual(
                readable,
                [],
                "slow-loris socket closed or answered before the 2s handshake deadline",
            )

            close_deadline = started + 5.0
            readable = []
            while not readable and time.monotonic() < close_deadline:
                readable, _, _ = select.select([sock], [], [], 0.05)
            self.assertTrue(readable, "server kept slow-loris hello socket open past the handshake deadline")
            closed_after = time.monotonic() - started
            self.assertGreaterEqual(closed_after, 1.5, "server closed slow-loris socket too early")
            self.assertLessEqual(closed_after, 5.0, "server closed slow-loris socket too late")

            try:
                data = sock.recv(1024)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                data = b""
            self.assertEqual(data, b"", "slow-loris hello must be closed without a response")

            try:
                sock.sendall(c3)
            except OSError:
                pass
            try:
                data = sock.recv(1024)
            except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                data = b""
            self.assertEqual(data, b"", "slow-loris hello must not be answered")

        ok_resps = tcp_exchange(
            bridge.port,
            [json.dumps({"id": "after_slow", "command": "hello", "params": {"token": bridge.token}})],
        )
        self.assertTrue(json.loads(ok_resps[0])["ok"])

    def test_buffered_socket_lines_cursor_boundaries_and_buffering(self):
        max_bytes = bmb.MAX_LINE_BYTES
        # Multiple lines arriving in one recv chunk stay buffered for later readlines.
        reader = bmb._BufferedSocketLines(_ChunkConn([b"first\nsecond\r\nthird"]))
        self.assertEqual(reader.readline(1024), b"first")
        self.assertEqual(reader.readline(1024), b"second\r")
        self.assertEqual(reader.readline(1024), b"third")
        self.assertIsNone(reader.readline(1024))

        # Exact max payload with LF or CRLF is accepted quickly; max+1 is rejected.
        for ending in (b"\n", b"\r\n"):
            payload = b"x" * max_bytes + ending
            chunks = [payload[i : i + 65536] for i in range(0, len(payload), 65536)]
            reader = bmb._BufferedSocketLines(_ChunkConn(chunks))
            started = time.monotonic()
            line = reader.readline(max_bytes)
            elapsed = time.monotonic() - started
            self.assertEqual(len(line) - (1 if ending == b"\r\n" else 0), max_bytes)
            self.assertLess(elapsed, 1.0, f"16MB readline took {elapsed:.3f}s ({ending!r})")

        for ending in (b"\n", b"\r\n"):
            over = b"x" * (max_bytes + 1) + ending
            reader = bmb._BufferedSocketLines(_ChunkConn([over]))
            with self.assertRaises(bmb.BridgeError) as ctx:
                reader.readline(max_bytes)
            self.assertEqual(ctx.exception.code, "IO_ERROR")
            self.assertEqual(ctx.exception.message, "Line exceeded size limit")


    def test_wait_for_work_event_driven_wakeup_and_no_lost_enqueue(self):
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

        # Idle wait honors its timeout when there is no work.
        started = time.monotonic()
        bridge.wait_for_work(0.05)
        self.assertGreaterEqual(time.monotonic() - started, 0.03)

        # A real TCP request enqueued while waiting wakes the loop promptly.
        client_ready = threading.Event()
        result = {}

        def _client():
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5.0) as sock:
                sock.settimeout(5.0)
                f = sock.makefile("r", encoding="utf-8")
                sock.sendall(
                    (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode(
                        "utf-8"
                    )
                )
                f.readline()
                client_ready.set()
                time.sleep(0.03)
                sock.sendall((json.dumps({"id": "c1", "command": "scene_read", "params": {}}) + "\n").encode("utf-8"))
                result["resp"] = json.loads(f.readline())

        t = threading.Thread(target=_client, daemon=True)
        t.start()
        self.assertTrue(client_ready.wait(timeout=2.0))
        started = time.monotonic()
        bridge.wait_for_work(2.0)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.1, f"enqueue wake took {elapsed:.3f}s on a 2.0s timeout")
        deadline = time.monotonic() + 2.0
        while "resp" not in result and time.monotonic() < deadline:
            bridge.pump(25.0)
        t.join(timeout=2.0)
        self.assertTrue(result.get("resp", {}).get("ok"), result)

        # Repeated enqueue/wait races must never lose a wakeup or block for the full timeout.
        for i in range(10):
            def _race_enqueue(delay=0.001 * (i % 3)):
                time.sleep(delay)
                done_ev = threading.Event()
                box = {"response": bmb._ok("x", {"pong": True})}
                bridge._sync_queue.put(("x", "scene_read", {}, done_ev, box))
                bridge._wake_event.set()

            th = threading.Thread(target=_race_enqueue, daemon=True)
            th.start()
            started = time.monotonic()
            bridge.wait_for_work(2.0)
            elapsed = time.monotonic() - started
            th.join(timeout=1.0)
            self.assertLess(elapsed, 0.1, f"race iteration {i} took {elapsed:.3f}s")
            while True:
                try:
                    bridge._sync_queue.get_nowait()
                except Exception:
                    break

        # Stop requested while waiting also wakes immediately.
        def _stop_later():
            time.sleep(0.03)
            bridge.request_stop()

        stopper = threading.Thread(target=_stop_later, daemon=True)
        stopper.start()
        started = time.monotonic()
        bridge.wait_for_work(2.0)
        elapsed = time.monotonic() - started
        stopper.join(timeout=1.0)
        self.assertLess(elapsed, 0.1, f"stop wake took {elapsed:.3f}s on a 2.0s timeout")
        self.assertTrue(bridge.stop_requested)

    def test_wave4_direct_tcp_rejects_non_dict_and_non_finite_json(self):
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        port = bridge.port
        token = bridge.token

        def raw_exchange(payload: str, timeout: float = 2.0) -> str:
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                f = sock.makefile("r", encoding="utf-8", errors="replace")
                sock.sendall(
                    (json.dumps({"id": "h", "command": "hello", "params": {"token": token}}) + "\n").encode("utf-8")
                )
                self.assertTrue(json.loads(f.readline())["ok"])
                sock.sendall((payload + "\n").encode("utf-8"))
                return f.readline().strip()

        for payload in ("[1,2]", '"hello"', "null"):
            resp = json.loads(raw_exchange(payload))
            self.assertFalse(resp["ok"], payload)
            self.assertEqual(resp["error"]["code"], "INVALID_PARAMS", payload)
        for payload in (
            '{"id":"n1","command":"status","params":{"x":NaN}}',
            '{"id":"n2","command":"status","params":{"x":Infinity}}',
            '{"id":"n3","command":"status","params":{"x":-Infinity}}',
        ):
            resp = json.loads(raw_exchange(payload))
            self.assertFalse(resp["ok"], payload)
            self.assertEqual(resp["error"]["code"], "INVALID_PARAMS", payload)
        resp = json.loads(raw_exchange('{"id":"ok","command":"ping","params":{}}'))
        self.assertTrue(resp["ok"], resp)
        bmb.shutdown_singleton()

    def test_wave4_outgoing_json_never_emits_non_finite_tokens(self):
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=2.0) as sock:
            sock.settimeout(5.0)
            f = sock.makefile("r", encoding="utf-8")
            sock.sendall(
                (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
            )
            self.assertTrue(json.loads(f.readline())["ok"])
            holder = {}

            def _client():
                sock.sendall(
                    (
                        json.dumps(
                            {
                                "id": "c1",
                                "command": "execute_bpy",
                                "params": {"code": "result = float('nan')", "timeout_ms": 5000},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
                holder["line"] = f.readline()

            t = threading.Thread(target=_client, daemon=True)
            t.start()
            deadline = time.monotonic() + 5.0
            while "line" not in holder and time.monotonic() < deadline:
                bridge.pump(25.0)
                time.sleep(0.005)
            t.join(timeout=1.0)
        line = holder.get("line", "")
        self.assertNotIn("NaN", line)
        self.assertNotIn("Infinity", line)
        parsed = json.loads(line)
        self.assertTrue(parsed["ok"], parsed)
        self.assertEqual(parsed["result"]["value"], "nan")
        bmb.shutdown_singleton()

    def test_wave4_gui_redraw_helper_tags_view3d_areas(self):
        import types as _types
        from unittest import mock
        import bridge.transport as bridge_transport

        area = mock.Mock()
        area.type = "VIEW_3D"
        win = _types.SimpleNamespace(screen=_types.SimpleNamespace(areas=[area]))
        wm = _types.SimpleNamespace(windows=[win])
        fake_bpy = _types.SimpleNamespace(app=_types.SimpleNamespace(background=False), data=_types.SimpleNamespace(window_managers=[wm]))
        bridge = bridge_transport.BlenderMCPBridge("127.0.0.1", 0, "tok", "headless", None)
        with mock.patch.object(bridge_transport, "bpy", fake_bpy):
            bridge._tag_gui_redraw()
        area.tag_redraw.assert_called_once()
        bridge._tag_gui_redraw()  # headless background no-op must not raise

    def test_wave5_execute_bpy_timeout_stress_never_leaks_trace_or_async_exc(self):
        codes = (
            "result = sum(range(300000))",
            "import time\ntime.sleep(0.02)\nresult = 'slept'",
            "import time\ntime.sleep(0.006)\nresult = 7",
        )
        timeouts = 0
        for i in range(60):
            timeout_ms = 5 + (i % 11)
            code = codes[i % len(codes)]
            try:
                res = bmb.handle_execute_bpy(None, {"code": code, "timeout_ms": timeout_ms})
                self.assertIn("value", res)
            except bmb.BridgeError as exc:
                self.assertEqual(exc.code, "TIMEOUT", f"iter {i}: {exc.message}")
                timeouts += 1
            except BaseException as exc:  # _ExecTimeout must never escape
                self.fail(f"iter {i} (timeout_ms={timeout_ms}): escaped {type(exc).__name__}: {exc}")
            self.assertIsNone(sys.gettrace(), f"iter {i} leaked trace function")
        self.assertGreater(timeouts, 0, "stress loop never exercised a timeout")

        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        for i in range(6):
            holder = {}

            def _client(i=i):
                with socket.create_connection(("127.0.0.1", bridge.port), timeout=5.0) as sock:
                    sock.settimeout(5.0)
                    f = sock.makefile("r", encoding="utf-8")
                    sock.sendall(
                        (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
                    )
                    f.readline()
                    sock.sendall(
                        (
                            json.dumps(
                                {
                                    "id": f"c{i}",
                                    "command": "execute_bpy",
                                    "params": {"code": "import time\ntime.sleep(0.05)\nresult = 1", "timeout_ms": 10},
                                }
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    holder["resp"] = json.loads(f.readline())

            t = threading.Thread(target=_client, daemon=True)
            t.start()
            deadline = time.monotonic() + 5.0
            while "resp" not in holder and time.monotonic() < deadline:
                bridge.pump(25.0)
                time.sleep(0.002)
            t.join(timeout=2.0)
            self.assertIn("resp", holder, f"pump iteration {i} produced no response")
            self.assertFalse(holder["resp"]["ok"], holder["resp"])
            self.assertEqual(holder["resp"]["error"]["code"], "TIMEOUT", holder["resp"])
            self.assertIsNone(sys.gettrace())
        self.assertEqual(bmb.handle_execute_bpy(None, {"code": "result = 123", "timeout_ms": 1000})["value"], 123)
        bmb.shutdown_singleton()

    def test_wave5_direct_tcp_overflowing_float_and_non_finite_response(self):
        from unittest import mock

        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        port = bridge.port
        token = bridge.token
        with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
            sock.settimeout(3.0)
            f = sock.makefile("r", encoding="utf-8", errors="replace")
            sock.sendall(('{"id":1e309,"command":"hello","params":{"token":"%s"}}\n' % token).encode("utf-8"))
            resp = json.loads(f.readline())
            self.assertFalse(resp["ok"], resp)
            self.assertEqual(resp["error"]["code"], "INVALID_PARAMS", resp)
            sock.sendall(
                (json.dumps({"id": "h", "command": "hello", "params": {"token": token}}) + "\n").encode("utf-8")
            )
            self.assertTrue(json.loads(f.readline())["ok"])
            sock.sendall(b'{"id":1e309,"command":"ping","params":{}}\n')
            resp = json.loads(f.readline())
            self.assertFalse(resp["ok"], resp)
            self.assertEqual(resp["error"]["code"], "INVALID_PARAMS", resp)
            sock.sendall((json.dumps({"id": "p1", "command": "ping", "params": {}}) + "\n").encode("utf-8"))
            resp = json.loads(f.readline())
            self.assertTrue(resp["ok"], resp)
            self.assertEqual(resp["id"], "p1")

        with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
            sock.settimeout(3.0)
            f = sock.makefile("r", encoding="utf-8", errors="replace")
            sock.sendall(
                (json.dumps({"id": "h", "command": "hello", "params": {"token": token}}) + "\n").encode("utf-8")
            )
            self.assertTrue(json.loads(f.readline())["ok"])
            holder = {}

            def _client():
                sock.sendall((json.dumps({"id": "nf", "command": "scene_read", "params": {}}) + "\n").encode("utf-8"))
                holder["line"] = f.readline()

            with mock.patch.object(
                bridge,
                "_dispatch_main",
                return_value={"value": float("inf"), "nested": [float("-inf"), float("nan")]},
            ):
                t = threading.Thread(target=_client, daemon=True)
                t.start()
                deadline = time.monotonic() + 3.0
                while "line" not in holder and time.monotonic() < deadline:
                    bridge.pump(25.0)
                    time.sleep(0.002)
                t.join(timeout=1.0)
            self.assertIn("line", holder, "non-finite response dropped the TCP connection")
            line = holder["line"]
            self.assertNotIn("Infinity", line)
            self.assertNotIn("NaN", line)
            parsed = json.loads(line)
            self.assertTrue(parsed["ok"], parsed)
            self.assertEqual(parsed["id"], "nf")
            sock.sendall((json.dumps({"id": "p2", "command": "ping", "params": {}}) + "\n").encode("utf-8"))
            self.assertTrue(json.loads(f.readline())["ok"])
        bmb.shutdown_singleton()


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestBridgeCore)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
