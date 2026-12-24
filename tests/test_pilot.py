from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cloud_control import budget, controller, handoff, ledger as ledger_mod, opencode_runtime, paths, report, resources, telemetry

import tempfile
TMP_BASE = Path(
    os.environ.get(
        "HYBRID_TEST_TMP",
        "/tmp/opencode" if Path("/tmp/opencode").is_dir() else tempfile.gettempdir(),
    )
) / "cloud-control-tests"
TMP_BASE.mkdir(parents=True, exist_ok=True)


def make_task(**over):
    t = {
        "id": "T-001",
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
        self.tmp = tempfile.TemporaryDirectory(dir=TMP_BASE, prefix="hy-test-")
        self.target = Path(self.tmp.name) / "target"
        self.target.mkdir()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir()
        self._orig_runs = paths.RUNS_DIR
        paths.RUNS_DIR = self.runs

    def tearDown(self):
        paths.RUNS_DIR = self._orig_runs
        self.tmp.cleanup()


class ReportValidatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=TMP_BASE, prefix="hy-report-")
        self.target = Path(self.tmp.name)
        self.task = make_task()
        self.ledger = ledger_mod.new_ledger("hy-test")
        self.ledger["artifacts"]["E-001"] = {"ref": "E-001", "kind": "evidence"}

    def tearDown(self):
        self.tmp.cleanup()

    def good(self, **over):
        d = {
            "task_id": "T-001",
            "status": "review",
            "summary": "Created answer.txt with the requested value.",
            "changed_paths": ["answer.txt"],
            "checks": [],
            "blockers": [],
            "decision_required": None,
            "artifact_refs": [],
        }
        d.update(over)
        return json.dumps(d)

    def test_good_and_fenced(self):
        self.assertTrue(report.validate_report(self.good(), self.task, self.ledger, self.target)["ok"])
        fenced = "```json\n" + self.good() + "\n```"
        self.assertTrue(report.validate_report(fenced, self.task, self.ledger, self.target)["ok"])

    def test_malformed_missing_extra(self):
        self.assertFalse(report.validate_report("not json", self.task, self.ledger, self.target)["ok"])
        d = json.loads(self.good()); del d["summary"]
        self.assertIn("missing_field:summary", report.validate_report(json.dumps(d), self.task, self.ledger, self.target)["errors"])
        d = json.loads(self.good()); d["extra"] = 1
        self.assertIn("unexpected_field", report.validate_report(json.dumps(d), self.task, self.ledger, self.target)["errors"])

    def test_pretty_formatted_report_fits_by_sanitized_content(self):
        payload = json.loads(self.good(changed_paths=[f"{'f' * 36}-{n}.txt" for n in range(28)]))
        raw = json.dumps(payload, indent=16)
        self.assertGreater(len(raw), report.DEFAULT_MAX_CHARS)
        compact = json.dumps(payload, separators=(",", ":"))
        self.assertLess(len(compact), report.DEFAULT_MAX_CHARS)
        res = report.validate_report(raw, self.task, self.ledger, self.target)
        self.assertTrue(res["ok"], res)
        self.assertNotIn("normalizations", res)

    def test_prose_and_fence_around_object_are_tolerated(self):
        text = "Here is my final report:\n```json\n" + self.good() + "\n```\nDone."
        self.assertTrue(report.validate_report(text, self.task, self.ledger, self.target)["ok"])

    def test_overlong_blocker_is_clamped_not_retried(self):
        blocker = ("token not attested; the session is not idle; " * 14).strip()
        raw = self.good(status="blocked", blockers=[blocker])
        res = report.validate_report(raw, self.task, self.ledger, self.target)
        self.assertTrue(res["ok"], res)
        self.assertLessEqual(len(res["report"]["blockers"][0]), 300)
        self.assertGreater(len(res["report"]["blockers"][0]), 200)
        self.assertFalse(res["report"]["blockers"][0].endswith(" "))
        self.assertIn("blocker_truncated", res["normalizations"])

    def test_oversize(self):
        raw = self.good(summary="x" * 2300 + " " + self.good())
        res = report.validate_report(raw, self.task, self.ledger, self.target)
        self.assertFalse(res["ok"])
        self.assertIn("report_oversize", res["errors"])
        # exception allows bounded larger report
        task_ex = dict(self.task, report_exception=True)
        self.assertTrue(report.validate_report(self.good(summary="x" * 2300), task_ex, self.ledger, self.target)["ok"])

    def test_secret_and_absolute_path_rejected(self):
        res = report.validate_report(self.good(summary="token is sk-abcdefghijklmnop"), self.task, self.ledger, self.target)
        self.assertFalse(res["ok"])
        self.assertTrue(any("secret_like" in e for e in res["errors"]))
        res = report.validate_report(self.good(summary="see /home/example/secret.txt and /home/node/.n8n"), self.task, self.ledger, self.target)
        self.assertTrue(res["ok"])
        self.assertNotIn("/home/", res["report"]["summary"])
        self.assertIn("[local-path]", res["report"]["summary"])

    def test_path_escape_rejected(self):
        for bad in ["/etc/passwd", "../outside.txt", "a/../../b"]:
            res = report.validate_report(self.good(changed_paths=[bad]), self.task, self.ledger, self.target)
            self.assertFalse(res["ok"], bad)

    def test_checks_evidence(self):
        bad = self.good(checks=[{"name": "c", "result": "pass", "evidence": None}])
        self.assertIn("missing_evidence_ref", report.validate_report(bad, self.task, self.ledger, self.target)["errors"])
        bad = self.good(checks=[{"name": "c", "result": "pass", "evidence": "E-999"}])
        self.assertIn("unknown_evidence_ref", report.validate_report(bad, self.task, self.ledger, self.target)["errors"])
        good = self.good(checks=[{"name": "c", "result": "pass", "evidence": "E-001"}])
        self.assertTrue(report.validate_report(good, self.task, self.ledger, self.target)["ok"])
        bad = self.good(status="blocked")
        self.assertIn("missing_blocker_reason", report.validate_report(bad, self.task, self.ledger, self.target)["errors"])


class ParserTests(unittest.TestCase):
    def test_parse_uses_only_final_message_text(self):
        lines = [
            json.dumps({"type": "text", "sessionID": "ses_x", "part": {"type": "text", "messageID": "m1", "text": "intermediate commentary"}}),
            json.dumps({"type": "text", "sessionID": "ses_x", "part": {"type": "text", "messageID": "m2", "text": "final json"}}),
            json.dumps({"type": "step_finish", "sessionID": "ses_x", "part": {"tokens": {"input": 5, "output": 2, "cache": {"read": 0}}}}),
        ]
        p = opencode_runtime.parse_opencode_output("\n".join(lines))
        self.assertEqual(p["text"], "final json")
        self.assertEqual(p["usage"]["input_tokens"], 5)

    def test_report_accepts_prose_before_final_json_object(self):
        task = make_task()
        ledger = ledger_mod.new_ledger("x")
        obj = {
            "task_id": "T-001", "status": "review", "summary": "done",
            "changed_paths": [], "checks": [], "blockers": [],
            "decision_required": None, "artifact_refs": [],
        }
        raw = "Short commentary before JSON.\n" + json.dumps(obj)
        res = report.validate_report(raw, task, ledger, Path("/tmp"))
        self.assertTrue(res["ok"])


class BudgetGateTests(TempEnvMixin, unittest.TestCase):
    def test_warning_and_limit(self):
        run_dir, meta = controller.create_run(
            self.target, "test", caps={"cloud_usd": 0.5, "cloud_attempts": 10, "wall_seconds": 1000, "local_gpu_seconds": 100, "renders": 0, "warn_fraction": 0.7}
        )
        counter = run_dir / "budget" / "cloud_attempts.jsonl"
        counter.write_text("\n".join(["{}"] * 7) + "\n")
        b = budget.assess(run_dir, meta, None, write_pause=False)
        self.assertTrue(b["warn_reached"])
        self.assertFalse(b["limit_reached"])
        counter.write_text("\n".join(["{}"] * 10) + "\n")
        gate = controller._gate(run_dir)
        self.assertIsNotNone(gate)
        self.assertEqual(gate["error"], "budget_limit")
        self.assertTrue((run_dir / "PAUSE").exists())
        self.assertTrue((run_dir / "control" / "PAUSE").exists())

    def test_unavailable_cloud_cost_is_not_reported_as_zero(self):
        run_dir, meta = controller.create_run(self.target, "test")
        b = budget.assess(run_dir, meta, None, write_pause=False)
        self.assertIsNone(b["checks"]["cloud_usd"]["used"])
        self.assertEqual(b["checks"]["cloud_usd"]["status"], "unavailable")

    def test_stop_marker_blocks(self):
        run_dir, meta = controller.create_run(self.target, "test")
        budget.make_markers(run_dir, "STOP")
        with mock.patch.object(controller, "run_worker") as rw:
            res = controller.delegate_task(run_dir, "T-001")
        self.assertEqual(res.get("error"), "run_stopped")
        rw.assert_not_called()


class ResourceTests(TempEnvMixin, unittest.TestCase):
    def test_foreign_resident_not_unloaded(self):
        run_dir, meta = controller.create_run(self.target, "test")
        with mock.patch.object(resources, "local_model_capacity", return_value={"gpu": {}, "ram": {}, "admission": {}, "residents": []}), \
             mock.patch.object(resources, "admission_status", return_value={"paused": False, "active_slots": 0, "queue": 0}), \
             mock.patch.object(resources, "resident_ids", return_value=["owner-model"]), \
             mock.patch.object(resources, "read_owned", return_value=None), \
             mock.patch.object(resources, "_run") as run:
            res = resources.ensure_role_ready(run_dir, meta["run_id"], "qwen4-worker")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "resident_occupied")
        run.assert_not_called()

    def test_switch_from_empty_and_match(self):
        run_dir, meta = controller.create_run(self.target, "test")
        cap = {"gpu": {"free_mib": 14000}, "ram": {"available_mib": 50000}, "admission": {}, "residents": []}
        probe_ok = {"ok": True, "probe": "inference", "model": "qwen4-35b-a3b-nvfp4-basalt-ram"}
        state = {"ids": []}
        import sys as _sys
        _sys.path.insert(0, str(paths.HOME / ".agents" / "scripts" / "llm-render-switcher"))
        import gpu_window as gw

        def residents_cap():
            return dict(cap, residents=[dict(id=i, health=True, state="active") for i in state["ids"]])

        def fake_swap(target, reason, **kw):
            state["ids"] = [target]
            return {"ok": True, "changed": True, "before": [], "after": [target]}

        with mock.patch.object(resources, "local_model_capacity", side_effect=residents_cap), \
             mock.patch.object(resources, "admission_status", return_value={"paused": False, "active_slots": 0, "queue": 0}), \
             mock.patch.object(resources, "resident_ids", side_effect=lambda: list(state["ids"])), \
             mock.patch.object(handoff, "probe_model", return_value=probe_ok), \
             mock.patch.object(resources, "write_owned") as wo, \
             mock.patch.object(gw, "swap", side_effect=fake_swap) as swap:
            res = resources.ensure_role_ready(run_dir, meta["run_id"], "qwen4-worker")
        self.assertTrue(res["ok"])
        self.assertTrue(res["switched"])
        swap.assert_called_once()
        wo.assert_called_once()
        with mock.patch.object(resources, "local_model_capacity", side_effect=residents_cap), \
             mock.patch.object(resources, "admission_status", return_value={"paused": False, "active_slots": 0, "queue": 0}), \
             mock.patch.object(resources, "resident_ids", side_effect=lambda: list(state["ids"])), \
             mock.patch.object(handoff, "probe_model", return_value=probe_ok), \
             mock.patch.object(gw, "swap") as swap2:
            res2 = resources.ensure_role_ready(run_dir, meta["run_id"], "qwen4-worker")
        self.assertTrue(res2["ok"])
        self.assertFalse(res2["switched"])
        swap2.assert_not_called()


class ControllerTests(TempEnvMixin, unittest.TestCase):
    def _fake_worker(self, report_obj=None, write_file=True):
        calls = {"n": 0}

        def fake(run_dir, meta, task):
            calls["n"] += 1
            target = Path(meta["target_path"])
            if write_file:
                (target / "answer.txt").write_text("42\n")
            obj = report_obj or {
                "task_id": task["id"],
                "status": "review",
                "summary": "Created answer.txt with 42.",
                "changed_paths": ["answer.txt"],
                "checks": [],
                "blockers": [],
                "decision_required": None,
                "artifact_refs": [],
            }
            return {
                "ok": True,
                "timed_out": False,
                "exit_code": 0,
                "sandbox": "bwrap",
                "duration_s": 1.5,
                "text": json.dumps(obj),
                "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "usage_status": "estimated"},
                "session_ids": ["ses_test"],
            }

        return fake, calls

    def _patch_resources(self):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(resources, "ensure_role_ready", return_value={"ok": True, "registry_id": "qwen4-35b-a3b-nvfp4-basalt-ram", "route": "bifrost-local/x"}))
        stack.enter_context(mock.patch.object(resources, "acquire_lease", return_value={"decision": "admitted", "lease_id": "L-1"}))
        rel = stack.enter_context(mock.patch.object(resources, "release_lease"))
        return stack, rel

    def test_success_check_close_and_no_replay(self):
        specs = [{"id": "T-001", "goal": "Create answer.txt with 42", "acceptance": "answer.txt contains 42", "commands": ["grep -qx 42 answer.txt"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        fake, calls = self._fake_worker()
        stack, rel = self._patch_resources()
        with stack, mock.patch.object(controller, "run_worker", fake):
            r = controller.delegate_task(run_dir, "T-001")
            self.assertTrue(r["ok"])
            self.assertEqual(r["state"], "review")
            self.assertTrue(r["report_ref"].startswith("R-"))
            self.assertNotIn("/home/", json.dumps(r))
            c = controller.check_task(run_dir, "T-001")
            self.assertTrue(c["ok"])
            self.assertEqual(c["check"], "pass")
            self.assertTrue(c["evidence_ref"].startswith("E-"))
            cl = controller.close_task(run_dir, "T-001")
            self.assertTrue(cl["ok"])
            self.assertEqual(cl["state"], "completed")
            again = controller.delegate_task(run_dir, "T-001")
            self.assertEqual(again["error"], "already_completed")
            self.assertEqual(calls["n"], 1)
            rel.assert_called_once()

    def test_failed_acceptance_and_retry_limit(self):
        specs = [{"id": "T-001", "goal": "Create answer.txt with 42", "acceptance": "answer.txt contains 42", "commands": ["grep -qx 99 answer.txt"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        fake, calls = self._fake_worker()
        stack, _ = self._patch_resources()
        with stack, mock.patch.object(controller, "run_worker", fake):
            self.assertTrue(controller.delegate_task(run_dir, "T-001")["ok"])
            c = controller.check_task(run_dir, "T-001")
            self.assertEqual(c["check"], "fail")
            self.assertEqual(c["state"], "failed")
            self.assertEqual(controller.close_task(run_dir, "T-001").get("error"), "task_not_in_review")
            # retry same failure class once more then escalation
            r2 = controller.delegate_task(run_dir, "T-001")
            self.assertTrue(r2["ok"])
            c2 = controller.check_task(run_dir, "T-001")
            self.assertEqual(c2["state"], "needs_approval")
            self.assertEqual(controller.delegate_task(run_dir, "T-001").get("error"), "approval_required")

    def test_invalid_report_retry_limit(self):
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        fake, calls = self._fake_worker(report_obj={"task_id": "WRONG"})
        stack, _ = self._patch_resources()
        # fake's report_obj missing required keys -> report_invalid
        with stack, mock.patch.object(controller, "run_worker", fake):
            r1 = controller.delegate_task(run_dir, "T-001")
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["error"], "report_rejected")
            self.assertEqual(r1["state"], "failed")
            r2 = controller.delegate_task(run_dir, "T-001")
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["state"], "needs_approval")
            r3 = controller.delegate_task(run_dir, "T-001")
            self.assertEqual(r3["error"], "approval_required")
            self.assertEqual(calls["n"], 2)

    def test_forbidden_path_report_rejected(self):
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        fake, _ = self._fake_worker(report_obj={
            "task_id": "T-001", "status": "review", "summary": "ok", "changed_paths": ["./../../etc/passwd"],
            "checks": [], "blockers": [], "decision_required": None, "artifact_refs": [],
        })
        stack, _ = self._patch_resources()
        with stack, mock.patch.object(controller, "run_worker", fake):
            r = controller.delegate_task(run_dir, "T-001")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "report_rejected")
        self.assertEqual(r["reason"], "forbidden_changed_path_escape")

    def test_local_unavailable_no_cloud_fallback(self):
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        with mock.patch.object(resources, "ensure_role_ready", return_value={"ok": False, "error": "resident_mismatch"}), \
             mock.patch.object(controller, "run_worker") as rw:
            r = controller.delegate_task(run_dir, "T-001")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "local_unavailable")
        self.assertEqual(r["reason"], "resident_mismatch")
        rw.assert_not_called()
        metrics = [json.loads(x) for x in (run_dir / "metrics.jsonl").read_text().splitlines() if x.strip()]
        worker_starts = [x for x in metrics if x.get("event") == "worker_start"]
        self.assertTrue(worker_starts)
        self.assertTrue(worker_starts[-1]["model"].startswith("bifrost-local/"))
        self.assertIn("local_unavailable", (run_dir / "metrics.jsonl").read_text())

    def test_review_task_check_close(self):
        specs = [{"id": "R-001", "goal": "Review calc.py", "acceptance": "review report", "commands": [], "role": "deepseek-reviewer", "kind": "review"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        fake, _ = self._fake_worker(report_obj={
            "task_id": "R-001", "status": "review", "summary": "Reviewed; calc.py has no visual approval claim.",
            "changed_paths": [], "checks": [], "blockers": [], "decision_required": None, "artifact_refs": [],
        }, write_file=False)
        stack, _ = self._patch_resources()
        with stack, mock.patch.object(controller, "run_worker", fake):
            self.assertTrue(controller.delegate_task(run_dir, "R-001")["ok"])
            c = controller.check_task(run_dir, "R-001")
            self.assertEqual(c["check"], "pass")
            self.assertTrue(controller.close_task(run_dir, "R-001")["ok"])

    def test_stop_resume_checkpoint_no_replay(self):
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["grep -qx 42 answer.txt"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        fake, calls = self._fake_worker()
        stack, _ = self._patch_resources()
        with stack, mock.patch.object(controller, "run_worker", fake):
            controller.delegate_task(run_dir, "T-001")
            controller.check_task(run_dir, "T-001")
            controller.close_task(run_dir, "T-001")
        stopped = controller.stop_run(run_dir)
        self.assertTrue(stopped["ok"])
        self.assertTrue((run_dir / "STOP").exists())
        self.assertEqual(controller.delegate_task(run_dir, "T-001").get("error"), "run_stopped")
        with mock.patch.object(controller, "launch_cloud", return_value={"pid": 999999, "raw_path": run_dir / "logs" / "x", "err_path": run_dir / "logs" / "y", "attempt_before": 0}) as lc:
            info, prompt = controller.resume_run(run_dir)
        self.assertIn("T-001", prompt)
        self.assertFalse((run_dir / "STOP").exists())
        self.assertFalse((run_dir / "control" / "STOP").exists())
        self.assertEqual(calls["n"], 1)
        self.assertIn("completed", prompt)
        lc.assert_called_once()

    def test_add_task_from_cloud_and_command_validation(self):
        run_dir, meta = controller.create_run(self.target, "natural language goal")
        r = controller.add_task_from_cloud(run_dir, {
            "goal": "Create answer.txt with 42",
            "acceptance": "answer.txt contains 42",
            "role": "qwen4-worker",
            "kind": "work",
            "commands": ["test -f answer.txt && grep -qx 42 answer.txt"],
        })
        self.assertTrue(r["ok"])
        self.assertEqual(r["task_id"], "T-001")
        self.assertEqual(r["state"], "queued")
        bad = controller.add_task_from_cloud(run_dir, {"goal": "x", "acceptance": "y", "commands": ["cat /home/example/secret"]})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "forbidden_absolute_path")
        bad2 = controller.add_task_from_cloud(run_dir, {"goal": "x", "acceptance": "y", "commands": ["sudo ls"]})
        self.assertFalse(bad2["ok"])
        self.assertEqual(bad2["error"], "dangerous_command")
        bad3 = controller.add_task_from_cloud(run_dir, {"goal": "x", "acceptance": "y", "role": "deepseek-reviewer", "kind": "work"})
        self.assertFalse(bad3["ok"])

    def test_owner_approval_requeues_needs_approval_task(self):
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        fake, calls = self._fake_worker(report_obj={"task_id": "WRONG"})
        stack, _ = self._patch_resources()
        with stack, mock.patch.object(controller, "run_worker", fake):
            controller.delegate_task(run_dir, "T-001")
            r2 = controller.delegate_task(run_dir, "T-001")
            self.assertEqual(r2["state"], "needs_approval")
            self.assertEqual(controller.delegate_task(run_dir, "T-001").get("error"), "approval_required")
            a = controller.approve_task(run_dir, "T-001", note="owner approved retry")
            self.assertTrue(a["ok"])
            self.assertEqual(a["state"], "queued")
        # after approval the task can be delegated again (changed hypothesis / worker)
        fake2, calls2 = self._fake_worker()
        stack2, _ = self._patch_resources()
        with stack2, mock.patch.object(controller, "run_worker", fake2):
            r3 = controller.delegate_task(run_dir, "T-001")
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["state"], "review")

    def test_add_task_rejects_command_path_not_in_goal(self):
        run_dir, meta = controller.create_run(self.target, "goal")
        bad = controller.add_task_from_cloud(run_dir, {
            "goal": "Create answer.txt with 42",
            "acceptance": "answer.txt contains 42",
            "role": "qwen4-worker",
            "kind": "work",
            "commands": ["test -f checks/asset-verify.txt"],
        })
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "acceptance_command_path_not_in_goal")
        good = controller.add_task_from_cloud(run_dir, {
            "goal": "Create answer.txt with 42",
            "acceptance": "answer.txt contains 42",
            "role": "qwen4-worker",
            "kind": "work",
            "commands": ["test -f answer.txt && grep -qx 42 answer.txt"],
        })
        self.assertTrue(good["ok"])

    def test_mcp_server_protocol(self):
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "test", task_specs=specs)
        env = os.environ.copy()
        env["CLOUD_CONTROL_RUN_DIR"] = str(run_dir)
        env["CLOUD_CONTROL_RUN_ID"] = meta["run_id"]
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "status", "arguments": {}}},
        ]
        cp = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts" / "cloud_control_mcp.py")],
            input="\n".join(json.dumps(m) for m in msgs) + "\n",
            capture_output=True,
            text=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)
        replies = [json.loads(line) for line in cp.stdout.splitlines() if line.strip()]
        self.assertEqual(len(replies), 3)
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "cloud_control")
        names = [t["name"] for t in replies[1]["result"]["tools"]]
        self.assertEqual(names, ["status", "add_task", "delegate", "check", "close"])
        status_payload = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertTrue(status_payload["ok"])
        self.assertNotIn("target_path", status_payload)
        self.assertEqual(status_payload["tasks"][0]["task_id"], "T-001")

    def test_cli_dry_run_from_separate_workspace(self):
        target = Path(self.tmp.name) / "separate"
        target.mkdir()
        cp = subprocess.run(
            [str(ROOT / "bin" / "cloud-control"), "run", "--target", str(target), "--dry-run"],
            cwd=str(target),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("Team: cloud-control", cp.stdout)
        self.assertIn("Run ID:", cp.stdout)
        self.assertIn("Budget:", cp.stdout)
        self.assertIn(f"Target: {target}", cp.stdout)
        self.assertEqual(list(target.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
