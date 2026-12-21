"""Exhaustive state-machine model checks for job lifecycle and VSE publish/rollback.

Model A explores every short interleaving (depth 4) of job operations on a real
`BlenderMCPBridge` with deterministic stubbed ticks and recording snapshots.
Model B injects a failure at every step of `_vse_commit_render_outputs`, cleanup failures during
rollback, output-path conflicts, and `_KeyInsertLog` rollback state preservation.

Run: blender.exe --background --factory-startup --python python/tests/test_state_machine_models.py
"""
import hashlib
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402
from bridge import transport as transport_mod  # noqa: E402


class RecordingSnapshot:
    created = []

    def __init__(self):
        self.captures = 0
        self.restores = 0
        self.raise_on_restore = None
        RecordingSnapshot.created.append(self)

    def capture(self):
        self.captures += 1

    def restore(self):
        self.restores += 1
        if self.raise_on_restore is not None:
            raise RuntimeError(self.raise_on_restore)


class JobLifecycleModelCheck(unittest.TestCase):
    OWNER = "owner-1"
    JOB_ID = "job_model_1"

    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        RecordingSnapshot.created = []
        self._patcher = mock.patch.object(transport_mod, "SceneStateSnapshot", RecordingSnapshot)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        bpy.ops.wm.read_factory_settings(use_empty=True)

    # ---- real bridge driver -------------------------------------------
    def _new_bridge_and_job(self, raise_on_restore=None):
        RecordingSnapshot.created = []
        bridge = bmb.BlenderMCPBridge("127.0.0.1", 0, "tok", "headless", None)
        state = {"public_result": None, "fail": False}

        def tick_fn(st):
            if st.get("fail"):
                raise RuntimeError("tick boom")
            st["public_result"] = {"done": True}
            return True

        jid = bridge.start_test_job("dummy", state, tick_fn, owner_request_id=self.OWNER)
        self.assertEqual(len(RecordingSnapshot.created), 1)
        snap = RecordingSnapshot.created[0]
        snap.raise_on_restore = raise_on_restore
        self.assertEqual(snap.captures, 1)
        return bridge, state, jid, snap

    def _request(self, bridge, mode, **params):
        payload = {"mode": mode}
        payload.update(params)
        return bridge.handle_authenticated_request(
            {"id": "model", "command": "render_capture", "params": payload}
        )

    def _apply_event(self, bridge, state, jid, snap, model, event):
        """Apply one event to real bridge + model; assert every observable invariant."""
        active = model["active"]
        cancel_requested = model["cancel_requested"]
        force_release = model["force_release"]
        final = model["final"]

        def finalize_cancelled(reason):
            return {"status": "cancelled", "reason": reason, "result": None}

        if event in ("tick", "tick_error"):
            if active:
                if cancel_requested:
                    model["final"] = finalize_cancelled("force_release" if force_release else "cancel_requested")
                    model["active"] = False
                elif event == "tick":
                    state["fail"] = False
                    model["final"] = {"status": "completed", "reason": None, "result": {"done": True}}
                    model["active"] = False
                else:
                    state["fail"] = True
                    model["final"] = {
                        "status": "failed",
                        "reason": "error",
                        "result": {"error": "tick boom"},
                    }
                    model["active"] = False
            # Post-terminal ticks must be no-ops; tick_fn is never invoked when inactive.
            if not active:
                state["fail"] = event == "tick_error"
            bridge._step_active_job()

        elif event == "cancel_owner_match":
            resp = self._request(bridge, "job_cancel", owner_request_id=self.OWNER, job_id=jid)
            self.assertTrue(resp["ok"], resp)
            res = resp["result"]
            if active:
                self.assertTrue(res["cancel_requested"], res)
                self.assertEqual(res["job_id"], jid)
                model["cancel_requested"] = True
            else:
                self.assertFalse(res["cancelled"])
                self.assertEqual(res["reason"], "no_active_job")

        elif event == "cancel_owner_mismatch":
            resp = self._request(bridge, "job_cancel", owner_request_id="other", job_id=jid)
            self.assertTrue(resp["ok"], resp)
            res = resp["result"]
            if active:
                self.assertFalse(res["cancelled"])
                self.assertEqual(res["reason"], "not_owner")
                self.assertEqual(res["active_job_id"], jid)
            else:
                self.assertEqual(res["reason"], "no_active_job")

        elif event == "cancel_job_mismatch":
            resp = self._request(bridge, "job_cancel", owner_request_id=self.OWNER, job_id="job_wrong")
            self.assertTrue(resp["ok"], resp)
            res = resp["result"]
            if active:
                self.assertFalse(res["cancelled"])
                self.assertEqual(res["reason"], "job_id_mismatch")
            else:
                self.assertEqual(res["reason"], "no_active_job")

        elif event == "cancel_legacy_none":
            resp = self._request(bridge, "job_cancel")
            self.assertTrue(resp["ok"], resp)
            res = resp["result"]
            if active:
                self.assertTrue(res["cancel_requested"], res)
                model["cancel_requested"] = True
            else:
                self.assertEqual(res["reason"], "no_active_job")

        elif event == "force_release_ttl":
            resp = self._request(bridge, "job_force_release", force=False, ttl_seconds=1000.0)
            if active:
                self.assertFalse(resp["ok"], resp)
                self.assertEqual(resp["error"]["code"], "BUSY_JOB")
            else:
                self.assertTrue(resp["ok"], resp)
                self.assertFalse(resp["result"]["released"])
                self.assertEqual(resp["result"]["reason"], "idle")

        elif event == "force_release_force":
            resp = self._request(bridge, "job_force_release", force=True, ttl_seconds=1000.0)
            self.assertTrue(resp["ok"], resp)
            res = resp["result"]
            if active:
                self.assertTrue(res["force_release_flagged"], res)
                model["cancel_requested"] = True
                model["force_release"] = True
            else:
                self.assertFalse(res["released"])
                self.assertEqual(res["reason"], "idle")

        elif event == "shutdown":
            bridge.shutdown()
            if active:
                model["final"] = finalize_cancelled("shutdown")
                model["active"] = False
            model["stopped"] = True

        else:
            raise AssertionError(f"unknown event {event}")

        # ---- invariants on every state ----
        actual_active = bridge.is_job_active()
        self.assertEqual(actual_active, model["active"], f"active mismatch after {event}")
        if model["final"] is not None:
            self.assertEqual(snap.restores, 1, f"snapshot must restore exactly once after {event}")
            status_resp = self._request(bridge, "job_status")
            self.assertTrue(status_resp["ok"], status_resp)
            st = status_resp["result"]
            self.assertEqual(st["job_id"], jid)
            self.assertEqual(st["status"], model["final"]["status"])
            self.assertEqual(st.get("reason"), model["final"]["reason"])
            self.assertIsNone(st.get("restore_error"))
            if model["final"]["result"] is None:
                self.assertIsNone(st.get("result"))
            else:
                self.assertEqual(st.get("result"), model["final"]["result"])
        else:
            self.assertEqual(snap.restores, 0, f"snapshot restored before terminal after {event}")
            status_resp = self._request(bridge, "job_status")
            self.assertTrue(status_resp["ok"], status_resp)
            st = status_resp["result"]
            self.assertEqual(st["job_id"], jid)
            self.assertEqual(st["status"], "running")
            self.assertEqual(bool(st["cancel_requested"]), model["cancel_requested"])
            self.assertEqual(st.get("owner_request_id"), self.OWNER)

    def _replay(self, events, raise_on_restore=None):
        bridge, state, jid, snap = self._new_bridge_and_job(raise_on_restore=raise_on_restore)
        model = {
            "active": True,
            "cancel_requested": False,
            "force_release": False,
            "final": None,
            "stopped": False,
        }
        for event in events:
            self._apply_event(bridge, state, jid, snap, model, event)
        if model["final"] is not None:
            # Post-terminal operations must never restore the snapshot again or alter the result.
            final_before = dict(model["final"])
            for extra in (
                "tick",
                "tick_error",
                "cancel_owner_match",
                "cancel_owner_mismatch",
                "cancel_job_mismatch",
                "cancel_legacy_none",
                "force_release_ttl",
                "force_release_force",
                "shutdown",
            ):
                self._apply_event(bridge, state, jid, snap, model, extra)
                self.assertEqual(snap.restores, 1, f"extra {extra} restored snapshot again")
                self.assertEqual(model["final"], final_before)
        return model

    def test_exhaustive_depth_4_interleavings_preserve_invariants(self):
        events = [
            "tick",
            "tick_error",
            "cancel_owner_match",
            "cancel_owner_mismatch",
            "cancel_job_mismatch",
            "cancel_legacy_none",
            "force_release_ttl",
            "force_release_force",
            "shutdown",
        ]
        # Model-only transition to prune terminal branches; terminal states are checked at their leaf.
        def step_model(model, ev):
            m = dict(model)
            if not m["active"]:
                return m
            if ev in ("tick", "tick_error"):
                if m["cancel_requested"]:
                    m["active"] = False
                elif ev == "tick":
                    m["active"] = False
                else:
                    m["active"] = False
            elif ev in ("cancel_owner_match", "cancel_legacy_none"):
                m["cancel_requested"] = True
            elif ev == "force_release_force":
                m["cancel_requested"] = True
                m["force_release"] = True
            elif ev == "shutdown":
                m["active"] = False
            return m

        sequences = []

        def walk(model, path, depth):
            sequences.append(list(path))
            if depth == 0 or not model["active"]:
                return
            for ev in events:
                nxt = step_model(model, ev)
                path.append(ev)
                walk(nxt, path, depth - 1)
                path.pop()

        initial = {"active": True, "cancel_requested": False, "force_release": False}
        walk(initial, [], 4)
        self.assertGreater(len(sequences), 1000, "model enumeration too small")
        terminal_seen = 0
        for seq in sequences:
            model = self._replay(seq)
            if model["final"] is not None:
                terminal_seen += 1
        self.assertGreater(terminal_seen, 100, "no terminal transitions exercised")

    def test_restore_error_is_recorded_without_crashing_finalize(self):
        bridge, state, jid, snap = self._new_bridge_and_job(raise_on_restore="restore exploded")
        bridge._step_active_job()
        self.assertFalse(bridge.is_job_active())
        self.assertEqual(snap.restores, 1)
        resp = self._request(bridge, "job_status")
        self.assertTrue(resp["ok"], resp)
        st = resp["result"]
        self.assertEqual(st["job_id"], jid)
        self.assertEqual(st["status"], "completed")
        self.assertIn("restore exploded", st.get("restore_error") or "")
        # The bridge remains usable and a second job finalizes normally.
        bridge._step_active_job()
        self.assertEqual(snap.restores, 1)
        RecordingSnapshot.created = []
        bridge2, state2, jid2, snap2 = self._new_bridge_and_job()
        bridge2._step_active_job()
        st2 = self._request(bridge2, "job_status")["result"]
        self.assertEqual(st2["job_id"], jid2)
        self.assertEqual(st2["status"], "completed")
        self.assertIsNone(st2.get("restore_error"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_hashes(root: Path) -> dict:
    return {
        str(p.relative_to(root)): sha256(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and not any(part.startswith(".vse_old_outputs_") for part in p.parts)
    }


class VseTransactionModelCheck(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_model_b_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fixtures(self, tag, old_frames=2, new_frames=3):
        root = self.tmp / tag
        out = root / "out"
        temp = root / "temp"
        (out / "frames").mkdir(parents=True, exist_ok=True)
        (temp / "frames").mkdir(parents=True, exist_ok=True)
        for i in range(1, old_frames + 1):
            (out / "frames" / f"frame_{i:04d}.png").write_bytes(f"old-{i}".encode())
        for i in range(1, new_frames + 1):
            (temp / "frames" / f"frame_{i:04d}.png").write_bytes(f"new-{i}".encode())
        (out / "audio_mix.wav").write_bytes(b"old-wav")
        (out / "vse_edit.mp4").write_bytes(b"old-mp4")
        (temp / "audio_mix.wav").write_bytes(b"new-wav")
        (temp / "vse_edit.mp4").write_bytes(b"new-mp4")
        return out, temp

    def _assert_previous_preserved(self, out: Path, before: dict, old_frames: int):
        self.assertEqual(tree_hashes(out), before)
        self.assertEqual((out / "frames" / "frame_0001.png").read_bytes(), b"old-1")
        self.assertEqual((out / "frames" / f"frame_{old_frames:04d}.png").read_bytes(), f"old-{old_frames}".encode())
        self.assertFalse((out / "frames" / f"frame_{old_frames + 1:04d}.png").exists())
        self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_failure_at_every_publish_step_restores_previous_outputs(self):
        # Record the exact os.replace call sequence of a successful commit.
        out, temp = self._fixtures("record")
        calls = []
        real_replace = os.replace

        def recording_replace(src, dst):
            calls.append((Path(src), Path(dst)))
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=recording_replace):
            bmb._vse_commit_render_outputs(out, temp, True, True)
        self.assertGreaterEqual(len(calls), 9, calls)

        expected_stages = []
        for src, dst in calls:
            if ".vse_old_outputs_" in str(dst):
                expected_stages.append("backup")
            elif src.parent == temp / "frames":
                expected_stages.append("frames")
            elif src == temp / "audio_mix.wav":
                expected_stages.append("audio")
            elif src == temp / "vse_edit.mp4":
                expected_stages.append("encode")
            else:
                self.fail(f"unexpected replace call {src} -> {dst}")

        for fail_index in range(len(calls)):
            with self.subTest(fail_index=fail_index, expected_stage=expected_stages[fail_index]):
                out, temp = self._fixtures(f"fail_{fail_index}")
                before = tree_hashes(out)
                counter = {"n": 0}

                def failing_replace(src, dst, fail_at=fail_index):
                    idx = counter["n"]
                    counter["n"] += 1
                    if idx == fail_at:
                        raise PermissionError(f"injected replace failure at step {fail_at}")
                    return real_replace(src, dst)

                with mock.patch("os.replace", side_effect=failing_replace):
                    with self.assertRaises(bmb.BridgeError) as ctx:
                        bmb._vse_commit_render_outputs(out, temp, True, True)
                err = ctx.exception
                self.assertEqual(err.code, "EXECUTION_ERROR")
                details = err.details or {}
                self.assertEqual(details.get("stage"), "commit")
                self.assertEqual(details.get("failed_stage"), expected_stages[fail_index])
                self.assertFalse(details.get("outputs_written"))
                self.assertFalse(details.get("outputs_from_this_call"))
                self.assertTrue(details.get("previous_outputs_preserved"))
                self.assertEqual(details.get("leftover_outputs"), [])
                self.assertIn("frames/frame_*.png", details.get("previous_outputs") or [])
                self.assertIn("audio_mix.wav", details.get("previous_outputs") or [])
                self.assertIn("vse_edit.mp4", details.get("previous_outputs") or [])
                self._assert_previous_preserved(out, before, old_frames=2)

    def test_cleanup_failure_during_rollback_reports_leftover_truthfully(self):
        real_replace = os.replace
        for failing_unlinks in (["frame_0002.png"], ["frame_0002.png", "frame_0003.png"]):
            with self.subTest(failing_unlinks=failing_unlinks):
                tag = "cleanup_" + "_".join(p.split("_")[1].split(".")[0] for p in failing_unlinks)
                out, temp = self._fixtures(tag, old_frames=1, new_frames=3)
                before = tree_hashes(out)
                leftover_paths = [out / "frames" / name for name in failing_unlinks]
                real_unlink = os.unlink
                real_remove = os.remove

                def fail_audio_replace(src, dst):
                    if Path(src) == temp / "audio_mix.wav" and Path(dst) == out / "audio_mix.wav":
                        raise PermissionError("injected audio publish failure")
                    return real_replace(src, dst)

                def failing_unlink(path, *args, **kwargs):
                    if Path(path) in leftover_paths:
                        raise PermissionError(f"injected cleanup failure for {path}")
                    return real_unlink(path, *args, **kwargs)

                def failing_remove(path, *args, **kwargs):
                    if Path(path) in leftover_paths:
                        raise PermissionError(f"injected cleanup failure for {path}")
                    return real_remove(path, *args, **kwargs)

                with mock.patch("os.replace", side_effect=fail_audio_replace), mock.patch(
                    "os.unlink", side_effect=failing_unlink
                ), mock.patch("os.remove", side_effect=failing_remove):
                    with self.assertRaises(bmb.BridgeError) as ctx:
                        bmb._vse_commit_render_outputs(out, temp, True, False)
                details = ctx.exception.details or {}
                self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
                self.assertEqual(details.get("failed_stage"), "audio")
                self.assertTrue(details.get("outputs_written"))
                self.assertTrue(details.get("outputs_from_this_call"))
                self.assertTrue(details.get("previous_outputs_preserved"))
                reported = details.get("leftover_outputs") or []
                for leftover in leftover_paths:
                    self.assertTrue(leftover.exists(), f"leftover {leftover} missing")
                    self.assertEqual(leftover.read_bytes(), f"new-{int(leftover.stem.split('_')[1])}".encode())
                    self.assertIn(str(leftover), reported)
                self.assertEqual((out / "frames" / "frame_0001.png").read_bytes(), b"old-1")
                self.assertEqual((out / "audio_mix.wav").read_bytes(), b"old-wav")
                self.assertEqual((out / "vse_edit.mp4").read_bytes(), b"old-mp4")
                self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_directory_conflicts_are_rejected_before_any_change(self):
        cases = (
            ("frames_dir_as_file", lambda out: (out / "frames").write_bytes(b"blocker"), "frames"),
            ("audio_dir", lambda out: (out / "audio_mix.wav").mkdir(parents=True), "audio"),
            ("mp4_dir", lambda out: (out / "vse_edit.mp4").mkdir(parents=True), "mp4"),
            (
                "frame_file_as_dir",
                lambda out: (
                    (out / "frames").mkdir(parents=True, exist_ok=True),
                    (out / "frames" / "frame_0001.png").mkdir(parents=True, exist_ok=True),
                ),
                "frame",
            ),
        )
        for tag, build_blocker, _kind in cases:
            with self.subTest(tag=tag):
                root = self.tmp / f"conflict_{tag}"
                out, temp = self._fixtures(f"conflict_src_{tag}", old_frames=0, new_frames=2)
                shutil.rmtree(out)
                out.mkdir(parents=True)
                build_blocker(out)
                before = {
                    str(p.relative_to(out)): ("dir" if p.is_dir() else sha256(p))
                    for p in sorted(out.rglob("*"))
                }
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb._vse_commit_render_outputs(out, temp, True, True)
                self.assertEqual(ctx.exception.code, "CONFLICT")
                details = ctx.exception.details or {}
                self.assertFalse(details.get("outputs_written"))
                after = {
                    str(p.relative_to(out)): ("dir" if p.is_dir() else sha256(p))
                    for p in sorted(out.rglob("*"))
                }
                self.assertEqual(after, before)
                self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_render_output_dir_file_is_conflict(self):
        bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "ModelVSE", "frame_end": 4})
        blocker = self.tmp / "not_a_dir.txt"
        blocker.write_text("keep", encoding="utf-8")
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_vse_edit(
                None,
                {
                    "action": "render",
                    "scene_name": "ModelVSE",
                    "output_dir": str(blocker),
                    "frame_start": 1,
                    "frame_end": 2,
                    "fps": 12,
                    "encode": False,
                    "audio": False,
                },
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertFalse((ctx.exception.details or {}).get("outputs_written"))
        self.assertEqual(blocker.read_text(encoding="utf-8"), "keep")

    # ---- _KeyInsertLog rollback --------------------------------------
    def _channelbag(self, owner):
        ad = owner.animation_data
        if ad is None or ad.action is None or ad.action_slot is None:
            return None
        return bmb.anim_utils.animdata_get_channelbag_for_assigned_slot(ad)

    def _key_states(self, owner, data_path, frame):
        cb = self._channelbag(owner)
        if cb is None:
            return []
        full = owner.path_from_id(data_path)
        out = []
        for fc in sorted((f for f in cb.fcurves if f.data_path == full), key=lambda f: f.array_index):
            kp = next((k for k in fc.keyframe_points if abs(k.co.x - frame) < 0.01), None)
            if kp is None:
                continue
            out.append(
                {
                    "index": fc.array_index,
                    "co": (round(kp.co.x, 6), round(kp.co.y, 6)),
                    "hl": (round(kp.handle_left.x, 6), round(kp.handle_left.y, 6)),
                    "hr": (round(kp.handle_right.x, 6), round(kp.handle_right.y, 6)),
                    "hlt": kp.handle_left_type,
                    "hrt": kp.handle_right_type,
                    "interp": kp.interpolation,
                    "easing": kp.easing,
                }
            )
        return out

    def test_key_insert_log_rollback_restores_preexisting_and_deletes_new_keys(self):
        obj = bpy.data.objects.new("KeyModelObj", None)
        bpy.context.scene.collection.objects.link(obj)
        obj.location = (0.0, 0.0, 0.0)
        obj.keyframe_insert("location", frame=1)
        obj.location = (1.0, 2.0, 3.0)
        obj.keyframe_insert("location", frame=5)
        cb = self._channelbag(obj)
        self.assertIsNotNone(cb)
        for fc in cb.fcurves:
            if fc.data_path != "location":
                continue
            for kp in fc.keyframe_points:
                kp.handle_left_type = "FREE"
                kp.handle_right_type = "FREE"
                kp.interpolation = "CONSTANT"
                kp.handle_left = (kp.co.x - 1.5, kp.co.y - 0.25)
                kp.handle_right = (kp.co.x + 1.5, kp.co.y + 0.25)
            fc.update()
        before_frame1 = self._key_states(obj, "location", 1)
        before_frame5 = self._key_states(obj, "location", 5)
        self.assertEqual(len(before_frame1), 3)
        self.assertEqual(len(before_frame5), 3)
        curves_before = len(cb.fcurves)

        log = bmb._KeyInsertLog(obj)
        obj.location = (7.0, 8.0, 9.0)
        log.insert(obj, "location", 9)
        log.replace(obj, "location", 5, 42.0)
        log.remove(obj, "location", 1)
        self.assertEqual(self._key_states(obj, "location", 1), [])
        self.assertEqual(len(self._key_states(obj, "location", 9)), 3)
        self.assertAlmostEqual(self._key_states(obj, "location", 5)[0]["co"][1], 42.0, places=4)

        log.rollback()
        self.assertEqual(self._key_states(obj, "location", 9), [])
        self.assertEqual(self._key_states(obj, "location", 1), before_frame1)
        self.assertEqual(self._key_states(obj, "location", 5), before_frame5)
        self.assertEqual(len(self._channelbag(obj).fcurves), curves_before)

    def test_key_insert_log_rollback_clears_new_action_when_owner_had_no_animation(self):
        obj = bpy.data.objects.new("KeyModelNoAnim", None)
        bpy.context.scene.collection.objects.link(obj)
        self.assertIsNone(obj.animation_data)
        actions_before = {a.name for a in bpy.data.actions}
        log = bmb._KeyInsertLog(obj)
        obj.location = (1.0, 2.0, 3.0)
        log.insert(obj, "location", 1)
        self.assertIsNotNone(obj.animation_data)
        log.rollback()
        self.assertIsNone(obj.animation_data)
        self.assertEqual({a.name for a in bpy.data.actions}, actions_before)


if __name__ == "__main__":
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite(
        [
            loader.loadTestsFromTestCase(JobLifecycleModelCheck),
            loader.loadTestsFromTestCase(VseTransactionModelCheck),
        ]
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
