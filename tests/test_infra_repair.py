"""Tests for the 2026-12-20 infrastructure repair: alerts, managed model
handoff, circuit breakers, preflight, productive-progress supervision,
rendering policy and the independent watchdog.

Incident under test: hy-20261220-134718-baa985 (400/400 cloud attempts,
0 completed tasks, 302 resident_occupied blocks, no owner warning).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cloud_control import alerts, breaker, budget, controller, handoff, paths, preflight, rendering, watchdog_daemon

TMP_BASE = Path(
    os.environ.get(
        "HYBRID_TEST_TMP",
        "/tmp/opencode" if Path("/tmp/opencode").is_dir() else tempfile.gettempdir(),
    )
) / "cloud-control-tests"
TMP_BASE.mkdir(parents=True, exist_ok=True)

FP_MUSE = "local_unavailable:resource:resident_occupied:muse-glimmer-1.5-30b-q4k:qwen4-worker"


def make_task(task_id="T-001", **over):
    t = {
        "id": task_id,
        "goal": "Create answer.txt with 42",
        "acceptance": "answer.txt exists and contains 42",
        "commands": [],
        "kind": "work",
        "role": "qwen4-worker",
        "report_exception": False,
    }
    t.update(over)
    return t


class TempEnvMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=TMP_BASE, prefix="hy-infra-")
        self.target = Path(self.tmp.name) / "target"
        self.target.mkdir()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir()
        self._orig_runs = paths.RUNS_DIR
        paths.RUNS_DIR = self.runs

    def tearDown(self):
        paths.RUNS_DIR = self._orig_runs
        self.tmp.cleanup()


def open_blocker(run_dir: Path, fp: str = FP_MUSE, role: str = "qwen4-worker", detail: str = "resident_occupied", task_id: str | None = None):
    """Open a global infra blocker in the run metadata (two occurrences)."""

    def mut(m):
        for _ in range(breaker.DEDUP_THRESHOLD):
            breaker.record_occurrence(m, fp, role=role, detail=detail, task_id=task_id)
        breaker.refresh_planning_pause(m)

    controller.update_run(run_dir, mut)


class AlertTests(TempEnvMixin, unittest.TestCase):
    def test_fanout_records_audit_journal_and_warning(self):
        run_dir, meta = controller.create_run(self.target, "test")
        with mock.patch.object(alerts, "_notify_desktop", return_value=False):
            res = alerts.send_alert(run_dir, meta, "test_condition", "something happened", fingerprint="fp1")
        self.assertTrue(res["ok"])
        self.assertFalse(res["deduplicated"])
        lines = (run_dir / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any("test_condition" in line for line in lines))
        meta2 = controller.read_json(run_dir / "run.json")
        self.assertIn("alert:test_condition", meta2.get("warnings") or [])
        journal = (run_dir / "logs" / "journal.jsonl").read_text(encoding="utf-8")
        self.assertIn("owner_alert", journal)

    def test_dedup_by_condition_and_fingerprint_within_cooldown(self):
        run_dir, meta = controller.create_run(self.target, "test")
        with mock.patch.object(alerts, "_notify_desktop", return_value=False):
            r1 = alerts.send_alert(run_dir, meta, "infra_blocker_open", "first", fingerprint="fp1")
            r2 = alerts.send_alert(run_dir, meta, "infra_blocker_open", "second", fingerprint="fp1")
            r3 = alerts.send_alert(run_dir, meta, "infra_blocker_open", "other fp", fingerprint="fp2")
            r4 = alerts.send_alert(run_dir, meta, "other_condition", "different", fingerprint="fp1")
        self.assertFalse(r1["deduplicated"])
        self.assertTrue(r2["deduplicated"])
        self.assertFalse(r3["deduplicated"])
        self.assertFalse(r4["deduplicated"])

    def test_origin_session_alert_bounded_and_gated(self):
        run_dir, meta = controller.create_run(self.target, "test")
        meta_no = dict(meta)
        meta_no["notify_session"] = None
        with mock.patch.object(alerts.subprocess, "run") as run:
            res = alerts._notify_origin_session(meta_no, "t", "b")
        self.assertFalse(res["ok"])
        run.assert_not_called()
        meta_with = dict(meta)
        meta_with["notify_session"] = "ses_abc123"
        with mock.patch.object(alerts, "Path") as ppath, mock.patch.object(alerts.subprocess, "run") as run:
            ppath.return_value.is_file.return_value = True
            run.return_value = mock.Mock(returncode=0,stdout=json.dumps({"data":{"id":"msg_test","sessionID":"ses_abc123"}}))
            res = alerts._notify_origin_session(meta_with, "t", "b" * 5000)
        self.assertTrue(res["ok"])
        prompt_sent = run.call_args[0][0][-1]
        self.assertLess(len(prompt_sent), 2000)

    def test_alert_never_raises_on_broken_dirs(self):
        run_dir, meta = controller.create_run(self.target, "test")
        with mock.patch.object(alerts, "_append_alerts_file", side_effect=OSError("boom")), \
             mock.patch.object(alerts, "_notify_desktop", return_value=False):
            res = alerts.send_alert(run_dir, meta, "x", "y", severity="warning")
        self.assertTrue(res["ok"])


class HandoffTests(TempEnvMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.transition=self.enterContext(mock.patch.object(handoff,"_transition",return_value={"ok":True}))

    def _run(self, handoff=True):
        caps = budget.load_profile("setup_smoke")
        return controller.create_run(self.target, "test", caps=caps, allow_model_handoff=handoff)

    def test_idle_foreign_resident_switches_and_records(self):
        run_dir, meta = self._run(handoff=True)
        with mock.patch.object(handoff.resources, "resident_ids", side_effect=[["muse-glimmer-1.5-30b-q4k"], ["qwen4-35b-a3b-nvfp4-basalt-ram"]]), \
             mock.patch.object(handoff.resources, "admission_status", return_value={"paused": False, "active_slots": 0, "queue": 0}), \
             mock.patch.object(handoff, "drain_wait", return_value=True), \
             mock.patch.object(handoff.resources, "_run", return_value=(0, "ok", "")), \
             mock.patch.object(handoff, "probe_model", return_value={"ok": True, "probe": "inference"}), \
             mock.patch.object(handoff.resources, "write_owned"):
            res = handoff.prepare(run_dir, meta, "qwen4-worker")
        self.assertTrue(res["ok"])
        self.assertTrue(res["switched"])
        self.assertEqual(res["previous_resident"], "muse-glimmer-1.5-30b-q4k")
        rec = handoff.read_record()
        self.assertIsInstance(rec, dict)
        self.assertEqual(rec["previous_resident"], "muse-glimmer-1.5-30b-q4k")
        self.assertEqual(rec["switched_to"], "qwen4-35b-a3b-nvfp4-basalt-ram")
        self.assertEqual(rec["run_id"], meta["run_id"])

    def test_unauthorized_foreign_resident_fails_closed(self):
        run_dir, meta = self._run(handoff=False)
        with mock.patch.object(handoff.resources, "resident_ids", return_value=["muse-glimmer-1.5-30b-q4k"]), \
             mock.patch.object(handoff.resources, "read_owned", return_value=None), \
             mock.patch.object(handoff.resources, "_run") as run:
            res = handoff.prepare(run_dir, meta, "qwen4-worker")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "resident_occupied")
        run.assert_not_called()

    def test_busy_resident_is_never_force_stopped(self):
        run_dir, meta = self._run(handoff=True)
        with mock.patch.object(handoff.resources, "resident_ids", return_value=["muse-glimmer-1.5-30b-q4k"]), \
             mock.patch.object(handoff.resources, "admission_status", return_value={"paused": False, "active_slots": 1, "queue": 0}), \
             mock.patch.object(handoff, "drain_wait", return_value=False), \
             mock.patch.object(handoff.resources, "_run") as run:
            res = handoff.prepare(run_dir, meta, "qwen4-worker")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "resident_busy_no_force")
        run.assert_not_called()

    def test_suitable_resident_is_reused_with_probe(self):
        run_dir, meta = self._run(handoff=True)
        with mock.patch.object(handoff.resources, "resident_ids", return_value=["qwen4-35b-a3b-nvfp4-basalt-ram"]), \
             mock.patch.object(handoff, "probe_model", return_value={"ok": True, "probe": "inference"}) as probe, \
             mock.patch.object(handoff.resources, "_run") as run:
            res = handoff.prepare(run_dir, meta, "qwen4-worker")
        self.assertTrue(res["ok"])
        self.assertFalse(res["switched"])
        self.assertTrue(res["reused"])
        probe.assert_called_once()
        run.assert_not_called()

    def test_restore_is_idle_only(self):
        run_dir, meta = self._run(handoff=True)
        handoff.write_record({"schema": 1, "run_id": meta["run_id"], "previous_resident": "muse-glimmer-1.5-30b-q4k", "switched_to": "qwen4-35b-a3b-nvfp4-basalt-ram", "state": "active"})
        with mock.patch.object(handoff.resources, "resident_ids", return_value=["qwen4-35b-a3b-nvfp4-basalt-ram"]), \
             mock.patch.object(handoff.resources, "admission_status", return_value={"paused": False, "active_slots": 1, "queue": 0}), \
             mock.patch.object(handoff.resources, "_run") as run:
            res = handoff.restore(run_meta=meta)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "admission_busy")
        run.assert_not_called()  # never forced
        self.assertIsInstance(handoff.read_record(), dict)  # obligation kept

    def test_cleanup_retries_only_original_obligation(self):
        run_dir, meta = self._run(handoff=True)
        rec = {"run_id": meta["run_id"], "previous_resident": "original", "switched_to": "worker"}
        handoff.write_record(rec)
        with mock.patch.object(handoff, "admission_busy", side_effect=[True, False]), \
             mock.patch.object(handoff, "drain_wait", return_value=True), \
             mock.patch.object(handoff.resources, "resident_ids", return_value=["worker"]), \
             mock.patch.object(handoff, "_transition", return_value={"ok": True}) as switch:
            result = controller._restore_handoff_after_run(run_dir, meta)
            self.assertEqual(result["restored"], "original")
            self.assertEqual(switch.call_count, 1)
            handoff.write_record(dict(rec, run_id="different"))
            self.assertEqual(handoff.restore(record=rec, run_meta=meta)["error"], "restore_obligation_changed")
            self.assertEqual(switch.call_count, 1)

    def test_restore_when_idle_switches_back_and_clears(self):
        run_dir, meta = self._run(handoff=True)
        handoff.write_record({"schema": 1, "run_id": meta["run_id"], "previous_resident": "muse-glimmer-1.5-30b-q4k", "switched_to": "qwen4-35b-a3b-nvfp4-basalt-ram", "state": "active"})
        with mock.patch.object(handoff.resources, "resident_ids", return_value=["qwen4-35b-a3b-nvfp4-basalt-ram"]), \
             mock.patch.object(handoff.resources, "admission_status", return_value={"paused": False, "active_slots": 0, "queue": 0}), \
             mock.patch.object(handoff.resources, "_run", return_value=(0, "ok", "")):
            res = handoff.restore(run_meta=meta)
        self.assertTrue(res["ok"])
        self.assertEqual(res["restored"], "muse-glimmer-1.5-30b-q4k")
        self.assertIsNone(handoff.read_record())

    def test_stale_record_is_recovered(self):
        handoff.write_record({"schema": 1, "run_id": "hy-dead-run", "previous_resident": "muse-glimmer-1.5-30b-q4k", "switched_to": "qwen4-35b-a3b-nvfp4-basalt-ram", "state": "active"})
        with mock.patch.object(handoff.resources, "resident_ids", return_value=["qwen4-35b-a3b-nvfp4-basalt-ram"]), \
             mock.patch.object(handoff.resources, "admission_status", return_value={"paused": False, "active_slots": 0, "queue": 0}), \
             mock.patch.object(handoff.resources, "_run", return_value=(0, "ok", "")):
            results = handoff.recover_stale()
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["ok"])
        self.assertIsNone(handoff.read_record())

    def test_lock_prevents_concurrent_switch(self):
        run_dir, meta = self._run(handoff=True)
        with handoff.locked():
            with mock.patch.object(handoff.resources, "resident_ids", return_value=["muse-glimmer-1.5-30b-q4k"]), \
                 mock.patch.object(handoff.resources, "admission_status", return_value={"paused": False, "active_slots": 0, "queue": 0}), \
                 mock.patch.object(handoff, "drain_wait", return_value=True), \
                 mock.patch.object(handoff.resources, "_run", return_value=(0, "ok", "")), \
                 mock.patch.object(handoff, "probe_model", return_value={"ok": True}):
                res = handoff.prepare(run_dir, meta, "qwen4-worker")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "handoff_busy")


class TransitionSafety(TempEnvMixin,unittest.TestCase):
    """Cloud Control's handover delegates to the canonical gpu_window owner.

    Patching gpu_window's primitives with an in-memory gate and resident set
    lets the real prepare/restore flow run through the real swap()/window()
    code without touching the live admission sidecar or GPU.
    """
    def setUp(self):
        super().setUp()
        import sys as _sys
        _sys.path.insert(0, str(paths.HOME / ".agents" / "scripts" / "llm-render-switcher"))
        import gpu_window as gw
        self.gw = gw
        self.ids = ["original"]
        self.gate = dict(ok=True, paused=False, active_slots=0, queue=0,
                         pause_id=None, reason=None)
        self.calls = []
        self.pause_hook = None
        self.enterContext(mock.patch.object(handoff.resources, "admission_status",
                                            side_effect=lambda: dict(self.gate)))
        self.enterContext(mock.patch.object(handoff.resources, "resident_ids",
                                            side_effect=lambda: list(self.ids)))
        self.enterContext(mock.patch.object(handoff.resources, "local_model_capacity",
                                            side_effect=lambda: dict(residents=[
                                                dict(id=i, health=True, state="active") for i in self.ids])))
        self.enterContext(mock.patch.object(handoff.resources, "write_owned"))
        self.enterContext(mock.patch.object(handoff, "release_render_engine", return_value={"ok": True}))
        self.enterContext(mock.patch.object(gw, "resident_ids", side_effect=lambda: list(self.ids)))
        self.enterContext(mock.patch.object(gw, "resident_rows", side_effect=lambda: [
            dict(id=i, health=True, state="active") for i in self.ids]))
        self.enterContext(mock.patch.object(gw, "gate_status",
                                            side_effect=lambda **kw: dict(self.gate, ok=True)))
        self.enterContext(mock.patch.object(gw, "control_call", side_effect=self.control))
        self.enterContext(mock.patch.object(gw, "local_model", side_effect=self.local_model))
        self.enterContext(mock.patch.object(gw, "release_idle_comfy",
                                            return_value={"released": True, "state": "stopped"}))
        self.enterContext(mock.patch.object(gw.time, "sleep"))

    def control(self, method, path, body=None, timeout=10.0, **kwargs):
        if method == "GET" and path == "/status":
            return 200, dict(self.gate, ok=True)
        if method == "POST" and path == "/pause":
            if self.gate.get("paused"):
                if body.get("pause_id") == self.gate.get("pause_id"):
                    return 200, {"ok": True, "paused": True,
                                 "pause_id": self.gate["pause_id"],
                                 "reason": self.gate["reason"]}
                return 409, {"ok": False, "paused": True,
                             "error": {"code": "pause_lease_mismatch"}}
            if self.pause_hook is not None:
                outcome = self.pause_hook(body)
                if outcome is not None:
                    return outcome
            self.gate.update(paused=True, reason=body.get("reason"),
                             pause_id="lease-1")
            return 200, dict(self.gate, ok=True)
        if method == "POST" and path == "/resume":
            if (self.gate.get("paused") and body.get("pause_id") is not None
                    and body.get("pause_id") != self.gate.get("pause_id")):
                return 409, {"ok": False, "paused": True,
                             "error": {"code": "pause_lease_mismatch"}}
            self.gate.update(paused=False, reason=None, pause_id=None,
                             active_slots=0, queue=0)
            return 200, {"ok": True, "paused": False}
        return 404, {"error": "not_found"}

    def local_model(self, *args, timeout=120.0):
        self.calls.append(list(args))
        if args[0] == "stop":
            self.assertTrue(self.gate["paused"])
            self.assertEqual(args[1:], (self.ids[0], "--yes", "--idle-only"))
            self.ids.clear()
            return mock.Mock(returncode=0, stdout="", stderr="")
        if args[0] == "switch":
            # the switch itself happens under our own pause lease
            self.assertTrue(self.gate["paused"])
            self.assertEqual(args[2:], ("--yes", "--free-vram"))
            self.ids[:] = [args[1]]
            return mock.Mock(returncode=0, stdout="", stderr="")
        return mock.Mock(returncode=0, stdout="", stderr="")

    def test_render_park_and_restore_after_failed_start(self):
        meta = dict(run_id="fixture", requires_rendering=True, allow_model_handoff=True,
                    caps={"renders": None}, _supervised_start=True)
        with mock.patch.object(rendering, "probe", side_effect=[
                dict(state="headroom", remedy="low", automatic_stop_supported=True), dict(state="start_failed")]):
            self.assertEqual(preflight.check_rendering(meta, None, True)["state"], preflight.BLOCKED)
        self.assertEqual(self.ids, [])
        self.assertFalse(self.gate["paused"])
        self.assertTrue(handoff.restore(run_meta=meta)["ok"])
        self.assertEqual(self.ids, ["original"])
        self.assertFalse(self.gate["paused"])

    def test_no_parking_outside_supervisor_or_with_queue(self):
        meta = dict(run_id="fixture", requires_rendering=True, allow_model_handoff=True,
                    caps={"renders": None})
        with mock.patch.object(rendering, "probe", return_value=dict(state="headroom", remedy="low", automatic_stop_supported=True)):
            preflight.check_rendering(meta, None, True)
            self.assertIsNone(handoff.read_record())
            self.gate["queue"] = 1
            preflight.check_rendering(dict(meta, _supervised_start=True), None, True)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.ids, ["original"])

    def test_hold_before_unrecoverable_park(self):
        meta = dict(run_id="fixture", requires_rendering=True, allow_model_handoff=True,
                    caps={"renders": None}, _supervised_start=True)
        with mock.patch.object(rendering, "probe", return_value=dict(state="headroom", remedy="low")):
            self.assertEqual(preflight.check_rendering(meta, None, True)["state"], preflight.BLOCKED)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.ids, ["original"])
        self.assertIsNone(handoff.read_record())

    def test_pause_failure_no_stop(self):
        self.pause_hook = lambda body: (503, {"ok": False, "error": "sidecar_unavailable"})
        self.assertFalse(handoff._transition(self.ids, "next", "me", 5)["ok"])
        self.assertEqual(self.ids, ["original"])
        self.assertEqual(self.calls, [])
        self.assertFalse(self.gate["paused"])

    def test_race_after_pause(self):
        def pause(body):
            self.gate.update(paused=True, reason=body.get("reason"), pause_id="lease-1",
                             active_slots=1)
            return 200, dict(self.gate, ok=True)
        self.pause_hook = pause
        self.assertFalse(handoff._transition(self.ids, "next", "me", 5)["ok"])
        self.assertEqual(self.ids, ["original"])
        self.assertEqual(self.calls, [])
        # the lease this transition took was released (no stuck indefinite pause)
        self.assertFalse(self.gate["paused"])

    def test_two_role_chain_restores_original(self):
        folder,meta=controller.create_run(self.target,"test",allow_model_handoff=True)
        def verify(*args):
            self.assertFalse(self.gate["paused"])
            self.assertEqual(handoff.read_record()["previous_resident"],"original")
            return {"ok":True,"probe":"inference"}
        with mock.patch.object(handoff,"probe_model",side_effect=verify):
            for role in ("qwen4-worker","visual-reviewer"):
                self.assertTrue(handoff.prepare(folder,meta,role)["ok"])
        self.assertTrue(handoff.restore(run_meta=meta)["ok"])
        self.assertEqual(self.ids,["original"])
        self.assertFalse(self.gate["paused"])

    def test_failed_probe_preserves_restore(self):
        folder,meta=controller.create_run(self.target,"test",allow_model_handoff=True)
        with mock.patch.object(handoff,"probe_model",return_value={"ok":False}):
            self.assertFalse(handoff.prepare(folder,meta,"qwen4-worker")["ok"])
        self.assertTrue(handoff.restore(run_meta=meta)["ok"])
        self.assertEqual(self.ids,["original"])

    def test_restore_refuses_unconfirmed_pause(self):
        rec=dict(run_id="fixture",previous_resident="other",switched_to="original")
        handoff.write_record(rec)
        self.pause_hook = lambda body: (503, {"ok": False, "error": "refused"})
        self.assertFalse(handoff.restore(run_meta=rec)["ok"])
        self.assertEqual(handoff.read_record(),rec)
        self.assertEqual(self.calls, [])

    def test_comfy_only(self):
        down=dict(running=False,ready=False,unknown=False,busy=False,managed=False,automatic_stop_supported=True)
        def status(**changes):
            return mock.Mock(returncode=0,stdout=json.dumps(dict(engines=dict(comfy=dict(down,**changes)))))
        with mock.patch.object(rendering,"managed_route_present",return_value=dict(binary=True,module=True)), \
             mock.patch.object(rendering.subprocess,"run") as call:
            for running in (True, False):
                call.side_effect=[status(automatic_stop_supported=False, running=running, ready=running, managed=running)]
                self.assertEqual(rendering.probe(True)["state"], "shutdown_unverified")
                self.assertEqual(call.call_count, 1)
                call.reset_mock()
            call.side_effect=[status(),mock.Mock(returncode=0),status(ready=True,running=True,managed=True)]
            self.assertTrue(rendering.probe(True)["ok"])
            self.assertEqual(call.call_args_list[1].args[0][1:],["start","comfy","--json"])
            for changes in (dict(running=True),dict(running=True,ready=True),dict(busy=True),dict(unknown=True)):
                call.side_effect=[status(**changes)]
                self.assertFalse(rendering.probe(True)["ok"])

    def test_unrecovered_render_stops_planning(self):
        with mock.patch.object(rendering,"probe",return_value={"ok":False,"state":"down"}):
            self.assertEqual(preflight.check_rendering({"caps":{"renders":None}},"film",True)["state"],preflight.BLOCKED)


class BreakerTests(TempEnvMixin, unittest.TestCase):
    def test_fingerprint_format(self):
        fp = breaker.fingerprint("local_unavailable", "resource", "resident_occupied", "qwen4-worker")
        self.assertEqual(fp, "local_unavailable:resource:resident_occupied:qwen4-worker")

    def test_dedup_threshold_opens_blocker_and_pauses_planning(self):
        meta: dict = {}
        b1 = breaker.record_occurrence(meta, FP_MUSE, role="qwen4-worker", detail="resident_occupied")
        self.assertNotEqual(b1["state"], "open")
        b2 = breaker.record_occurrence(meta, FP_MUSE, role="qwen4-worker", detail="resident_occupied")
        self.assertEqual(b2["state"], "open")
        self.assertTrue(breaker.refresh_planning_pause(meta))
        self.assertTrue(breaker.planning_paused(meta))
        blk = breaker.dispatch_blocked(meta, "qwen4-worker", "local_unavailable")
        self.assertIsNotNone(blk)
        self.assertEqual(blk["fingerprint"], FP_MUSE)
        # Other roles are not blocked by this fingerprint.
        self.assertIsNone(breaker.dispatch_blocked(meta, "deepseek-reviewer", "local_unavailable"))

    def test_flapping_escalates_to_exhausted(self):
        meta: dict = {}
        breaker.record_occurrence(meta, FP_MUSE)
        breaker.record_occurrence(meta, FP_MUSE)
        breaker.mark_recovery_attempt(meta, FP_MUSE, True)
        self.assertEqual(meta["infra_blockers"][FP_MUSE]["state"], "recovered")
        b = breaker.record_occurrence(meta, FP_MUSE)
        self.assertEqual(b["state"], "exhausted")
        self.assertIn("flapping", b.get("terminal_reason", ""))

    def test_recovery_exhaustion_is_bounded(self):
        meta: dict = {}
        breaker.record_occurrence(meta, FP_MUSE)
        breaker.record_occurrence(meta, FP_MUSE)
        breaker.mark_recovery_attempt(meta, FP_MUSE, False, "still broken")
        self.assertEqual(meta["infra_blockers"][FP_MUSE]["state"], "open")
        self.assertTrue(breaker.recovery_due(meta, FP_MUSE))
        breaker.mark_recovery_attempt(meta, FP_MUSE, False, "still broken")
        self.assertEqual(meta["infra_blockers"][FP_MUSE]["state"], "exhausted")
        self.assertFalse(breaker.recovery_due(meta, FP_MUSE))

    def test_delegate_returns_infra_blocked_without_burning_attempts(self):
        run_dir, meta = controller.create_run(self.target, "test", task_specs=[make_task()])
        open_blocker(run_dir)
        with mock.patch.object(controller.resources, "ensure_role_ready") as ready:
            res = controller.delegate_task(run_dir, "T-001")
        self.assertEqual(res["error"], "infra_blocked")
        self.assertEqual(res["fingerprint"], FP_MUSE)
        ready.assert_not_called()
        ledger = controller.LedgerStore(run_dir).read()
        self.assertEqual(ledger["tasks"]["T-001"]["attempts"], 0)

    def test_add_task_refused_while_planning_paused(self):
        run_dir, meta = controller.create_run(self.target, "test")
        open_blocker(run_dir)
        res = controller.add_task_from_cloud(run_dir, {"goal": "another task", "acceptance": "done"})
        self.assertEqual(res["error"], "planning_paused")
        ledger = controller.LedgerStore(run_dir).read()
        self.assertEqual(len(ledger["tasks"]), 0)

    def test_recovery_cycle_recovers_and_requeues(self):
        run_dir, meta = controller.create_run(self.target, "test", task_specs=[make_task()])
        open_blocker(run_dir, task_id="T-001")
        store = controller.LedgerStore(run_dir)
        with store.locked() as ledger:
            ledger["tasks"]["T-001"]["state"] = "blocked"
            ledger["tasks"]["T-001"]["blocker"] = f"auto_retry_exhausted:{FP_MUSE}"
        with mock.patch.object(handoff, "prepare", return_value={"ok": True, "switched": True}) as prep, \
             mock.patch.object(alerts, "send_alert") as al:
            res = controller._run_recovery_cycle(run_dir)
        self.assertEqual(res["recovered"], [FP_MUSE])
        self.assertEqual(res["requeued"], 1)
        prep.assert_called_once()
        ledger = controller.LedgerStore(run_dir).read()
        self.assertEqual(ledger["tasks"]["T-001"]["state"], "queued")
        meta2 = controller.read_json(run_dir / "run.json")
        self.assertFalse(meta2["planning_paused"])
        self.assertEqual(meta2["infra_blockers"][FP_MUSE]["state"], "recovered")
        al.assert_called()

    def test_incident_shape_attempts_stop_growing(self):
        """Replay of hy-20261220-134718-baa985: one resident_occupied
        fingerprint across many tasks. Attempts must stop growing after the
        dedup threshold instead of burning one cloud attempt per task."""
        caps = budget.load_profile("setup_smoke")
        caps["continuous_loop"] = True  # the incident ran in loop mode
        specs = [make_task(f"T-{i:03d}") for i in range(1, 12)]
        run_dir, meta = controller.create_run(self.target, "test", caps=caps, task_specs=specs)
        total_attempts = 0
        infra_blocked = 0
        for i in range(1, 12):
            task_id = f"T-{i:03d}"
            with mock.patch.object(controller.resources, "ensure_role_ready", return_value={"ok": False, "error": "resident_occupied", "residents": ["muse-glimmer-1.5-30b-q4k"], "remedy": "handoff"}):
                res = controller.delegate_task(run_dir, task_id)
            if res.get("error") == "infra_blocked":
                infra_blocked += 1
                continue
            ledger = controller.LedgerStore(run_dir).read()
            total_attempts += int((ledger["tasks"].get(task_id) or {}).get("attempts") or 0)
        self.assertGreater(infra_blocked, 0)
        # Only the occurrences before the blocker opened consume attempts
        # (bounded by the dedup threshold), not one per task.
        self.assertLessEqual(total_attempts, breaker.DEDUP_THRESHOLD)
        meta_now = controller.read_json(run_dir / "run.json")
        self.assertTrue(breaker.planning_paused(meta_now))


class PreflightTests(TempEnvMixin, unittest.TestCase):
    def test_cap_semantics(self):
        self.assertEqual(budget.cap_semantics(0), "disabled")
        self.assertEqual(budget.cap_semantics(-1), "disabled")
        self.assertEqual(budget.cap_semantics(5), "bounded")
        self.assertEqual(budget.cap_semantics(None), "unmetered")
        self.assertEqual(budget.cap_semantics("unmetered"), "unmetered")
        self.assertEqual(budget.cap_semantics("UNMETERED"), "unmetered")
        self.assertEqual(budget.cap_semantics("nonsense"), "disabled")  # fail closed

    def test_rendering_required_but_profile_disabled_blocks(self):
        meta = {"caps": {"renders": 0, "cloud_attempts": 100, "wall_seconds": 3600}, "orchestrator": {"route": "x"}}
        item = preflight.check_rendering(meta, "render a video commercial", True, recover=False)
        self.assertEqual(item["state"], preflight.BLOCKED)
        self.assertIn("renders", item["detail"])

    def test_rendering_not_required_passes_without_probe(self):
        meta = {"caps": {"renders": None}, "orchestrator": {"route": "x"}}
        item = preflight.check_rendering(meta, "refactor the code", False, recover=False)
        self.assertEqual(item["state"], preflight.PASS)

    def test_rendering_job_detection(self):
        self.assertTrue(rendering.job_requires_rendering("make a video commercial"))
        self.assertFalse(rendering.job_requires_rendering("refactor the parser"))
        self.assertTrue(rendering.job_requires_rendering("refactor", True))
        self.assertFalse(rendering.job_requires_rendering("make a video", False))

    def test_workspace_root_and_home_rejected(self):
        self.assertEqual(preflight.check_workspace(Path("/"))["state"], preflight.BLOCKED)
        self.assertEqual(preflight.check_workspace(paths.HOME)["state"], preflight.BLOCKED)

    def test_workspace_inside_lab_repo_rejected(self):
        inside = paths.PILOT_ROOT / "some-dir"
        self.assertEqual(preflight.check_workspace(inside)["state"], preflight.BLOCKED)

    def test_valid_workspace_passes(self):
        self.assertEqual(preflight.check_workspace(self.target)["state"], preflight.PASS)

    def test_job_profile_incompatible_render_goal(self):
        meta = {"caps": {"renders": 0, "cloud_attempts": 100, "wall_seconds": 3600}, "orchestrator": {"route": "x"}}
        item = preflight.check_job_profile(meta, "render a video", True)
        self.assertEqual(item["state"], preflight.BLOCKED)

    def test_job_profile_zero_attempts_blocks(self):
        meta = {"caps": {"renders": None, "cloud_attempts": 0, "wall_seconds": 3600}, "orchestrator": {"route": "x"}}
        item = preflight.check_job_profile(meta, "plain work", False)
        self.assertEqual(item["state"], preflight.BLOCKED)

    def test_report_shape_and_state_rollup(self):
        report = {
            "checks": [
                {"name": "a", "state": preflight.PASS, "detail": "", "remedy": None},
                {"name": "b", "state": preflight.RECOVERABLE, "detail": "", "remedy": "r"},
            ],
            "blocked": [],
            "recoverable": ["b"],
        }
        self.assertIn("[!!] b", preflight.summarize_report(report))


class ProgressTests(TempEnvMixin, unittest.TestCase):
    def test_review_submission_is_not_replayed(self):
        run_dir, _ = controller.create_run(self.target, "test", watchdog_enabled=False)
        args = dict(role="nemochonk-reviewer", goal="Review one shot", acceptance="Return verdict")
        self.assertTrue(controller.add_task_from_cloud(run_dir, args)["ok"])
        duplicate = controller.add_task_from_cloud(run_dir, dict(args, goal="Review  one shot"))
        self.assertEqual(duplicate["error"], "duplicate_review")
        self.assertEqual(len(controller.LedgerStore(run_dir).read()["tasks"]), 1)

    def test_productive_delta_only_counts_productive_metrics(self):
        before = {"completed": 2, "validated_reports": 3, "evidence_refs": 4, "local_gpu_seconds": 10.0, "renders": 1}
        churn = dict(before)
        self.assertFalse(controller._productive_delta(before, churn))
        completed = dict(before, completed=3)
        self.assertTrue(controller._productive_delta(before, completed))
        gpu = dict(before, local_gpu_seconds=11.0)
        self.assertFalse(controller._productive_delta(before, gpu))
        renders = dict(before, renders=2)
        self.assertFalse(controller._productive_delta(before, renders))
        self.assertFalse(controller._productive_delta(before, dict(before, evidence_refs=5, validated_reports=4)))

    def test_review_failure_requires_smaller_packet(self):
        for reason in ("worker_timeout", "worker_failed", "report_invalid", "report_oversize"):
            task = make_task(role="deepseek-reviewer", kind="review")
            self.assertEqual(controller._worker_timeout({}, task, 900), 240)
            self.assertEqual(controller._worker_timeout({"caps": {"watchdog_inactivity_s": 100}}, task, 900), 80)
            state = controller._record_failure({"events": []}, task, reason, "worker", continuous_loop=True)
            self.assertEqual(state, "blocked")
            self.assertEqual(task["blocker"], f"split_review_required:{reason}")

    def test_metrics_ignore_ledger_churn(self):
        run_dir, meta = controller.create_run(self.target, "test")
        ledger = {"tasks": {}}
        # Task churn: created, failed, blocked — none is productive.
        for i in range(1, 6):
            ledger["tasks"][f"T-{i:03d}"] = {"id": f"T-{i:03d}", "state": "blocked", "attempts": 3, "failure_counts": {"local_unavailable": 3}, "evidence_refs": []}
        metrics = controller._productive_metrics(run_dir, meta, ledger)
        self.assertEqual(metrics["completed"], 0)
        self.assertEqual(metrics["validated_reports"], 0)
        self.assertEqual(metrics["evidence_refs"], 0)

    def test_zero_productive_guard_pauses_instead_of_planning(self):
        caps = budget.load_profile("setup_smoke")
        caps["continuous_loop"] = True
        caps["zero_progress_alert_s"] = 0.01
        caps["max_tasks"] = 96
        # Wide wall so aging started_at (for the zero window) does not trip
        # the wall_seconds budget limit first.
        caps["wall_seconds"] = 100000
        run_dir, meta = controller.create_run(self.target, "video work", caps=caps, task_specs=[make_task()], watchdog_enabled=False)

        def age(m):
            from datetime import datetime, timezone, timedelta
            m["started_at"] = (datetime.now(timezone.utc)-timedelta(seconds=30)).isoformat()

        controller.update_run(run_dir, age)
        fake_pf = {"state": preflight.PASS, "checks": [], "blocked": [], "recoverable": []}
        with mock.patch.object(controller, "_start_watchdog", return_value=True), \
             mock.patch.object(controller, "_stop_watchdog"), \
             mock.patch.object(alerts, "send_alert", return_value={"channels":{"origin_chat":{"ok":True}}}) as al:
            result = controller.supervise_run(
                run_dir,
                "video work",
                segment_runner=lambda p: {"status": "partial", "summary": {}, "wait": {}},
                preflight_report=fake_pf,
            )
        self.assertEqual(result["status"], "needs_approval")
        self.assertEqual(result["blocker"], "zero_productive_work")
        conditions = [c.args[2] for c in al.call_args_list]
        self.assertIn("zero_productive_work", conditions)

    def test_productive_progress_resets_no_progress(self):
        caps = budget.load_profile("setup_smoke")
        caps["continuous_loop"] = True
        caps["zero_progress_alert_s"] = 0  # guard disabled for this test
        caps["max_cloud_segments"] = 4
        specs = [make_task(f"T-{i:03d}") for i in range(1, 5)]
        run_dir, meta = controller.create_run(self.target, "test", caps=caps, task_specs=specs, watchdog_enabled=False)
        fake_pf = {"state": preflight.PASS, "checks": [], "blocked": [], "recoverable": []}
        calls = {"n": 0}

        def segment(prompt_text):
            calls["n"] += 1
            if calls["n"] % 2 == 1:
                # Productive segment: complete the next seeded task.
                idx = (calls["n"] + 1) // 2
                task_id = f"T-{idx:03d}"
                store = controller.LedgerStore(run_dir)
                with store.locked() as ledger:
                    task = ledger["tasks"].get(task_id)
                    if task:
                        task["state"] = "completed"
                        task["report_ref"] = f"tasks/{task_id}/report.json"
            return {"status": "partial", "summary": {}, "wait": {"stalled": True}}

        result = controller.supervise_run(run_dir, "test", segment_runner=segment, preflight_report=fake_pf)
        # Segments alternate productive/unproductive. Productive progress must
        # reset no_progress, so the run survives to segment 4 (max_segments)
        # instead of stopping with no_progress after two unproductive ones.
        self.assertEqual(calls["n"], 4)
        self.assertNotEqual(result["blocker"], "no_progress")


class RenderingPolicyTests(TempEnvMixin, unittest.TestCase):
    def test_interrupted_submission_never_requeues_on_resume(self):
        run_dir, _ = controller.create_run(self.target, "film", task_specs=[make_task()],
                                           requires_rendering=True, watchdog_enabled=False)
        store = controller.LedgerStore(run_dir)
        with store.locked() as ledger:
            ledger["tasks"]["T-001"].update(state="running", attempts=1)
        for _ in range(2):
            self.assertEqual(controller._requeue_interrupted(run_dir), 0)
            task = store.read()["tasks"]["T-001"]
            self.assertEqual(task["state"], "blocked")
            self.assertEqual(task["blocker"], "reconcile_interrupted_submission")
            self.assertEqual(task["attempts"], 1)

    def test_unmetered_renders_never_limit(self):
        caps = budget.load_profile("setup_smoke")
        caps["renders"] = None
        run_dir, meta = controller.create_run(self.target, "test", caps=caps)
        controller.update_run(run_dir, lambda m: m.__setitem__("renders_used", 50))
        meta = controller.read_json(run_dir / "run.json")
        b = budget.assess(run_dir, meta, None, write_pause=False)
        self.assertFalse(b["limit_reached"])
        self.assertEqual(b["checks"]["renders"]["semantics"], "unmetered")
        self.assertEqual(b["checks"]["renders"]["used"], 50)

    def test_disabled_renders_trip_on_any_use(self):
        caps = budget.load_profile("setup_smoke")
        caps["renders"] = 0
        run_dir, meta = controller.create_run(self.target, "test", caps=caps)
        controller.update_run(run_dir, lambda m: m.__setitem__("renders_used", 1))
        meta = controller.read_json(run_dir / "run.json")
        b = budget.assess(run_dir, meta, None, write_pause=False)
        self.assertTrue(b["limit_reached"])
        self.assertIn("renders", b["limit_reasons"])
        self.assertEqual(b["checks"]["renders"]["semantics"], "disabled")

    def test_bounded_renders_warn_then_limit(self):
        caps = budget.load_profile("setup_smoke")
        caps["renders"] = 4
        caps["warn_fraction"] = 0.7
        run_dir, meta = controller.create_run(self.target, "test", caps=caps)
        controller.update_run(run_dir, lambda m: m.__setitem__("renders_used", 3))
        meta = controller.read_json(run_dir / "run.json")
        b = budget.assess(run_dir, meta, None, write_pause=False)
        self.assertFalse(b["limit_reached"])
        self.assertIn("renders", b["warn_reasons"])
        controller.update_run(run_dir, lambda m: m.__setitem__("renders_used", 4))
        meta = controller.read_json(run_dir / "run.json")
        b = budget.assess(run_dir, meta, None, write_pause=False)
        self.assertTrue(b["limit_reached"])

    def test_meter_report_counts_only_workspace_video_outputs(self):
        report = {
            "changed_paths": [
                "out/video.mp4",
                "out/video.mp4",  # duplicate collapses
                "../escape.mp4",
                "/abs/escape.mp4",
                "notes.txt",
                42,
            ]
        }
        metered = rendering.meter_report(report)
        self.assertEqual(metered["count"], 1)
        self.assertEqual(metered["outputs"], ["out/video.mp4"])

    def test_long_session_profile_renders_unmetered(self):
        caps = budget.load_profile("long_session")
        self.assertEqual(budget.cap_semantics(caps.get("renders")), "unmetered")
        smoke = budget.load_profile("setup_smoke")
        self.assertEqual(budget.cap_semantics(smoke.get("renders")), "disabled")

    def test_cloud_caps_never_unmetered(self):
        # cloud caps are hard bounds regardless of profile notes.
        caps = budget.load_profile("long_session")
        self.assertEqual(budget.cap_semantics(caps.get("cloud_attempts")), "bounded")
        self.assertEqual(budget.cap_semantics(caps.get("cloud_usd")), "bounded")


class WatchdogDaemonTests(TempEnvMixin, unittest.TestCase):
    def test_stale_heartbeat_detected(self):
        run_dir, meta = controller.create_run(self.target, "test")
        controller.write_heartbeat(run_dir, segment=1, phase="running")
        hb = controller.read_json(run_dir / "heartbeat.json")
        hb["epoch"] = hb["epoch"] - 300
        controller.write_json_private(run_dir / "heartbeat.json", hb)
        fired = watchdog_daemon.check_once(run_dir)
        conditions = [f["condition"] for f in fired]
        self.assertIn("stale_heartbeat", conditions)

    def test_fresh_heartbeat_not_flagged(self):
        run_dir, meta = controller.create_run(self.target, "test")
        controller.write_heartbeat(run_dir, segment=1, phase="running")
        fired = watchdog_daemon.check_once(run_dir)
        conditions = [f["condition"] for f in fired]
        self.assertNotIn("stale_heartbeat", conditions)

    def test_zero_productive_window_detected(self):
        caps = budget.load_profile("setup_smoke")
        caps["zero_progress_alert_s"] = 0.01
        run_dir, meta = controller.create_run(self.target, "test", caps=caps, watchdog_enabled=False)
        controller.update_run(run_dir, lambda m: m.__setitem__("started_at", "2026-12-20T08:00:00Z"))
        fired = watchdog_daemon.check_once(run_dir)
        conditions = [f["condition"] for f in fired]
        self.assertIn(watchdog_daemon.ZERO_PRODUCTIVE_CONDITION, conditions)

    def test_open_blocker_flagged(self):
        run_dir, meta = controller.create_run(self.target, "test")
        open_blocker(run_dir)
        fired = watchdog_daemon.check_once(run_dir)
        conds = [f for f in fired if f["condition"] == "infra_blocker"]
        self.assertTrue(conds)
        self.assertEqual(conds[0]["fingerprint"], FP_MUSE)

    def test_run_watchdog_exits_on_terminal_status(self):
        run_dir, meta = controller.create_run(self.target, "test", watchdog_enabled=False)
        controller.update_run(run_dir, lambda m: m.__setitem__("status", "completed"))
        res = watchdog_daemon.run_watchdog(run_dir, interval_s=0.1, one_shot=True)
        self.assertEqual(res["exited"], "terminal_status")

    def test_run_watchdog_one_shot_returns(self):
        run_dir, meta = controller.create_run(self.target, "test", watchdog_enabled=False)
        res = watchdog_daemon.run_watchdog(run_dir, interval_s=0.1, one_shot=True)
        self.assertEqual(res["exited"], "one_shot")

    def test_run_watchdog_exits_on_stop_marker(self):
        run_dir, meta = controller.create_run(self.target, "test", watchdog_enabled=False)
        budget.make_markers(run_dir, "STOP")
        res = watchdog_daemon.run_watchdog(run_dir, interval_s=0.1, one_shot=True)
        self.assertEqual(res["exited"], "stop_marker")


class RunMetaTests(TempEnvMixin, unittest.TestCase):
    def test_create_run_records_repair_fields(self):
        caps = budget.load_profile("long_session")
        run_dir, meta = controller.create_run(self.target, "render a video", caps=caps, notify_session="ses_xyz", watchdog_enabled=False)
        self.assertEqual(meta["notify_session"], "ses_xyz")
        self.assertTrue(meta["allow_model_handoff"])  # continuous_loop default
        self.assertTrue(meta["requires_rendering"])
        self.assertTrue(meta["render_access"])
        self.assertFalse(meta["watchdog"]["enabled"])
        self.assertEqual(meta["infra_blockers"], {})
        self.assertFalse(meta["planning_paused"])

    def test_handoff_default_off_without_continuous_loop(self):
        run_dir, meta = controller.create_run(self.target, "plain work")
        self.assertFalse(meta["allow_model_handoff"])

    def test_render_access_follows_job_requirement(self):
        run_dir, meta = controller.create_run(self.target, "refactor the parser")
        self.assertFalse(meta["render_access"])
        run_dir2, meta2 = controller.create_run(self.target, "make a video", requires_rendering=True)
        self.assertTrue(meta2["render_access"])


if __name__ == "__main__":
    unittest.main()
