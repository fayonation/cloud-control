from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cloud_control import budget, controller, opencode_runtime, paths, resources, snapshot, telemetry, visual, watchdog

TMP_BASE = Path(os.environ.get("HYBRID_TEST_TMP", "/tmp/opencode" if Path("/tmp/opencode").is_dir() else tempfile.gettempdir())) / "cloud-control-tests"
TMP_BASE.mkdir(parents=True, exist_ok=True)


class TempEnvMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=TMP_BASE, prefix="hy-long-")
        self.target = Path(self.tmp.name) / "target"
        self.target.mkdir()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir()
        self._orig_runs = paths.RUNS_DIR
        paths.RUNS_DIR = self.runs
        # A simulated segment must never touch workstation admission or engines.
        self.enterContext(mock.patch.object(controller.preflight,"run_preflight",
                                           return_value={"state":"PASS","run_ready":True}))
        self.enterContext(mock.patch.object(controller,"_start_watchdog",return_value=False))

    def tearDown(self):
        paths.RUNS_DIR = self._orig_runs
        self.tmp.cleanup()

    def _patch_resources(self):
        stack = contextlib.ExitStack()
        stack.enter_context(
            mock.patch.object(
                resources,
                "ensure_role_ready",
                return_value={"ok": True, "registry_id": "qwen4-35b-a3b-nvfp4-basalt-ram", "route": "bifrost-local/x"},
            )
        )
        stack.enter_context(mock.patch.object(resources, "acquire_lease", return_value={"decision": "admitted", "lease_id": "L-1"}))
        stack.enter_context(mock.patch.object(resources, "release_lease"))
        return stack

    def _fake_worker(self):
        def fake(run_dir, meta, task):
            target = Path(meta["target_path"])
            if task["id"] == "T-001":
                (target / "answer.txt").write_text("42\n")
                path = "answer.txt"
            else:
                (target / "second.txt").write_text("ok\n")
                path = "second.txt"
            obj = {
                "task_id": task["id"],
                "status": "review",
                "summary": "Created requested file.",
                "changed_paths": [path],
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
                "duration_s": 0.1,
                "text": json.dumps(obj),
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "usage_status": "estimated"},
                "session_ids": ["ses_test"],
            }

        return fake


class BasaltRoutingTests(unittest.TestCase):
    def test_roles_and_pilot_model_ids_use_basalt(self):
        roles = controller.load_roles()["local"]
        worker = roles["qwen4-worker"]
        self.assertEqual(worker["registry_id"], "qwen4-35b-a3b-nvfp4-basalt-ram")
        self.assertEqual(worker["model"], "bifrost--qwen4-35b-a3b-nvfp4-basalt-ram")
        self.assertEqual(worker["route"], "bifrost-local/bifrost--qwen4-35b-a3b-nvfp4-basalt-ram")
        vis = roles["visual-reviewer"]
        self.assertEqual(vis["registry_id"], "qwen4-35b-a3b-nvfp4-basalt")
        self.assertEqual(vis["route"], "bifrost-local/bifrost--qwen4-35b-a3b-nvfp4-basalt")
        self.assertIn("qwen4-35b-a3b-nvfp4-basalt-ram", resources.PILOT_MODEL_IDS)
        self.assertIn("qwen4-35b-a3b-nvfp4-basalt", resources.PILOT_MODEL_IDS)
        self.assertNotIn("qwen4-35b-a3b-ud-q4-k-xl", resources.PILOT_MODEL_IDS)
        self.assertEqual(visual._visual_role().get("registry_id"), "qwen4-35b-a3b-nvfp4-basalt")

    def test_project_config_and_agents_have_no_old_strata_default(self):
        old = "qwen4-35b-a3b-ud-q4-k-xl"
        for rel in (
            "config/roles.json",
            ".opencode/opencode.json",
            ".opencode/agents/qwen4-worker.md",
            ".opencode/agents/visual-reviewer.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn(old, text, rel)
        cfg = json.loads((ROOT / ".opencode/opencode.json").read_text())
        models = cfg["providers"]["bifrost-local"]["models"]
        self.assertIn("bifrost--qwen4-35b-a3b-nvfp4-basalt-ram", models)
        self.assertIn("bifrost--qwen4-35b-a3b-nvfp4-basalt", models)

    def test_xdg_config_derives_models_from_roles(self):
        tmp = tempfile.TemporaryDirectory(dir=TMP_BASE, prefix="hy-xdg-")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        run_dir = base / "run"
        run_dir.mkdir()
        for role, expected in (("worker", "qwen4-worker"), ("reviewer", "deepseek-reviewer")):
            xdg = base / f"xdg-{role}"
            opencode_runtime.build_xdg_config(xdg, run_dir, "hy-test", base, session_role=role, orchestrator="mimo", sandbox=True)
            cfg = json.loads((xdg / "opencode" / "opencode.json").read_text())
            roles = controller.load_roles()["local"]
            self.assertEqual(cfg["model"], roles[expected]["route"])
            self.assertEqual(cfg["default_agent"], expected)
            models = cfg["providers"]["bifrost-local"]["models"]
            self.assertIn(roles["qwen4-worker"]["model"], models)
            self.assertIn(roles["visual-reviewer"]["model"], models)
            self.assertIn(roles["deepseek-reviewer"]["model"], models)


class DeadlineAndProfileTests(TempEnvMixin, unittest.TestCase):
    def test_long_session_profile_and_first_trial_unchanged(self):
        first = budget.load_profile("first_trial")
        self.assertEqual(first["cloud_usd"], 1.0)
        self.assertEqual(first["cloud_attempts"], 100)
        self.assertEqual(first["wall_seconds"], 7200)
        self.assertEqual(first["local_gpu_seconds"], 1800)
        self.assertEqual(first["renders"], 0)
        long = budget.load_profile("long_session")
        self.assertEqual(long["hours"], 8)
        self.assertEqual(long["max_hours"], 24)
        self.assertEqual(long["wall_seconds"], 28800)
        self.assertEqual(long["cloud_attempts"], 400)
        self.assertEqual(long["local_gpu_seconds"], 7200)
        self.assertEqual(long["max_tasks"], 96)
        self.assertEqual(long["max_cloud_segments"], 144)
        self.assertTrue(long["continuous_loop"])
        self.assertEqual(long["run_disk_mb"], 2048)

    def test_cli_dry_run_hours_profiles_and_bounds(self):
        bin_path = str(ROOT / "bin" / "cloud-control")
        cp = subprocess.run([bin_path, "run", "--target", str(self.target), "--dry-run"], capture_output=True, text=True, timeout=20)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("Budget profile: first_trial", cp.stdout)
        self.assertIn("wall_seconds<=7200", cp.stdout)
        cp = subprocess.run([bin_path, "run", "--target", str(self.target), "--hours", "8", "--dry-run"], capture_output=True, text=True, timeout=20)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("Budget profile: long_session", cp.stdout)
        self.assertIn("Hours: 8", cp.stdout)
        self.assertIn("local_gpu_seconds<=28800", cp.stdout)
        cp = subprocess.run([bin_path, "run", "--target", str(self.target), "--hours", "9", "--dry-run"], capture_output=True, text=True, timeout=20)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("local_gpu_seconds<=32400", cp.stdout)
        self.assertIn("cloud_attempts<=400", cp.stdout)
        cp = subprocess.run(
            [bin_path, "run", "--target", str(self.target), "--budget-profile", "long_session", "--hours", "12", "--dry-run"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("wall_seconds<=43200", cp.stdout)
        cp = subprocess.run([bin_path, "run", "--target", str(self.target), "--hours", "25", "--dry-run"], capture_output=True, text=True, timeout=20)
        self.assertEqual(cp.returncode, 2)
        cp = subprocess.run(
            [bin_path, "run", "--target", str(self.target), "--budget-profile", "first_trial", "--hours", "3", "--dry-run"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(cp.returncode, 2)
        self.assertIn("exceeds budget profile first_trial", cp.stderr)
        cp = subprocess.run([bin_path, "--help"], capture_output=True, text=True, timeout=20)
        self.assertEqual(cp.returncode, 0)
        for cmd in ("logs", "list", "export"):
            self.assertIn(cmd, cp.stdout)

    def test_deadline_persisted_and_resume_keeps_deadline(self):
        caps = budget.load_profile("long_session")
        run_dir, meta = controller.create_run(self.target, "x", caps=caps)
        self.assertIsNotNone(meta["deadline_at"])
        self.assertEqual(meta["hours"], 8)
        deadline_file = json.loads((run_dir / "deadline.json").read_text())
        self.assertEqual(deadline_file["hours"], 8)
        deadline_before = meta["deadline_at"]
        budget.make_markers(run_dir, "STOP")
        with mock.patch.object(controller, "launch_cloud") as lc:
            controller.prepare_resume(run_dir)
            lc.assert_not_called()
        after = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(after["deadline_at"], deadline_before)
        self.assertEqual(after["hours"], 8)
        self.assertFalse((run_dir / "STOP").exists())


class SupervisorTests(TempEnvMixin, unittest.TestCase):
    def _sys_specs(self):
        return [
            {"id": "T-001", "goal": "Create answer.txt with 42", "acceptance": "answer.txt contains 42", "commands": ["test -f answer.txt"], "role": "qwen4-worker"},
            {"id": "T-002", "goal": "Create second.txt", "acceptance": "second.txt exists", "commands": ["test -f second.txt"], "role": "qwen4-worker"},
        ]

    def test_auto_continues_across_segments_without_replay(self):
        run_dir, meta = controller.create_run(self.target, "Original task", task_specs=self._sys_specs())
        prompts = []
        worker_calls = []

        def fake_worker(run_dir, meta, task):
            worker_calls.append(task["id"])
            return self._fake_worker()(run_dir, meta, task)

        def segment(prompt_text):
            prompts.append(prompt_text)
            # Complete one queued task per cloud segment.
            ledger = controller.LedgerStore(run_dir).read()
            for task in ledger["tasks"].values():
                if task["state"] == "queued":
                    tid = task["id"]
                    self.assertTrue(controller.delegate_task(run_dir, tid)["ok"])
                    self.assertEqual(controller.check_task(run_dir, tid)["check"], "pass")
                    self.assertTrue(controller.close_task(run_dir, tid)["ok"])
                    break
            return {"status": "partial", "summary": {}, "wait": {}}

        with self._patch_resources(), mock.patch.object(controller, "run_worker", fake_worker):
            result = controller.supervise_run(run_dir, "Original task", segment_runner=segment)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0], "Original task")
        self.assertIn("Continue this Cloud Control long-session run", prompts[1])
        self.assertIn("Checkpoint JSON:", prompts[1])
        self.assertEqual(worker_calls, ["T-001", "T-002"])
        final_meta = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(final_meta["segments"], 2)
        self.assertTrue((run_dir / "heartbeat.json").is_file())
        journal = (run_dir / "logs" / "journal.jsonl").read_text()
        self.assertIn("supervisor_start", journal)
        self.assertEqual(journal.count("segment_start"), 2)
        status = controller.status_for_cloud(run_dir)
        self.assertIn("deadline_at", status["deadline"])
        self.assertIsNotNone(status["heartbeat"]["ts"])
        self.assertIsNotNone(status["checkpoint"]["id"])

    def test_no_progress_stops_with_needs_approval(self):
        run_dir, meta = controller.create_run(
            self.target,
            "Do work",
            task_specs=[{"id": "T-001", "goal": "x.txt", "acceptance": "x.txt", "commands": ["true"], "role": "qwen4-worker"}],
        )
        calls = []

        def segment(prompt_text):
            calls.append(prompt_text)
            return {"status": "partial", "summary": {}, "wait": {}}

        result = controller.supervise_run(run_dir, "Do work", segment_runner=segment)
        self.assertEqual(result["status"], "needs_approval")
        self.assertEqual(result["blocker"], "no_progress")
        self.assertEqual(len(calls), 2)
        self.assertTrue((run_dir / "PAUSE").exists())
        final_meta = json.loads((run_dir / "run.json").read_text())
        self.assertIn("no_progress", final_meta["warnings"])
        self.assertEqual(final_meta["supervisor_blocker"], "no_progress")

    def test_stalled_segment_counts_as_no_progress(self):
        run_dir, meta = controller.create_run(
            self.target,
            "Do work",
            task_specs=[{"id": "T-001", "goal": "x.txt", "acceptance": "x.txt", "commands": ["true"], "role": "qwen4-worker"}],
        )
        calls = []

        def segment(prompt_text):
            calls.append(prompt_text)
            return {"status": "needs_approval", "summary": {}, "wait": {"stalled": True}}

        result = controller.supervise_run(run_dir, "Do work", segment_runner=segment)
        self.assertEqual(result["status"], "needs_approval")
        self.assertEqual(result["blocker"], "no_progress")
        self.assertEqual(len(calls), 2)

    def test_stop_before_segment_and_deadline(self):
        specs = [{"id": "T-001", "goal": "x.txt", "acceptance": "x.txt", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, _ = controller.create_run(self.target, "Do work", task_specs=specs)
        budget.make_markers(run_dir, "STOP")
        called = []

        def segment(prompt_text):
            called.append(prompt_text)
            return {"status": "partial", "summary": {}, "wait": {}}

        result = controller.supervise_run(run_dir, "Do work", segment_runner=segment)
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(called, [])
        # resume clears STOP and prepares status created; expire deadline then supervise.
        controller.prepare_resume(run_dir)
        meta = json.loads((run_dir / "run.json").read_text())
        meta["deadline_at"] = "2000-01-01T00:00:00Z"
        (run_dir / "run.json").write_text(json.dumps(meta))
        result = controller.supervise_run(run_dir, "Do work", segment_runner=segment)
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(result["blocker"], "deadline_reached")
        self.assertEqual(called, [])

    def test_supervisor_lock_prevents_duplicate_active_run(self):
        run_dir, _ = controller.create_run(self.target, "Do work", task_specs=[])

        def segment(prompt_text):
            return {"status": "partial", "summary": {}, "wait": {}}

        with controller._supervisor_lock(run_dir):
            with self.assertRaises(RuntimeError):
                controller.supervise_run(run_dir, "Do work", segment_runner=segment)

    def test_wait_segment_watchdog_stalls_and_kills_owned_process(self):
        run_dir, _ = controller.create_run(self.target, "Do work")
        child = subprocess.Popen(["/bin/sleep", "10"], start_new_session=True)
        info = {"pid": child.pid, "raw_path": run_dir / "logs" / "cloud-1.raw.jsonl"}
        try:
            started = time.monotonic()
            res = controller._wait_cloud_segment(run_dir, info, inactivity_s=0.25)
            elapsed = time.monotonic() - started
        finally:
            try:
                os.killpg(child.pid, 9)
            except OSError:
                pass
        self.assertTrue(res["stalled"], res)
        self.assertLess(elapsed, 5.0)
        with self.assertRaises(OSError):
            os.kill(child.pid, 0)
        child.returncode = -9
        journal = (run_dir / "logs" / "journal.jsonl").read_text()
        self.assertIn("watchdog_stall", journal)

    def test_watchdog_unit_progress_and_stall(self):
        wd = watchdog.Watchdog(inactivity_s=10)
        wd.last_progress = 100.0
        self.assertTrue(wd.observe("a", now=100.0))
        self.assertFalse(wd.stalled(now=105.0))
        self.assertTrue(wd.observe("b", now=106.0))
        self.assertFalse(wd.stalled(now=115.0))
        self.assertTrue(wd.stalled(now=117.0))

    def test_disk_cap_blocks_before_segment(self):
        caps = {
            "cloud_usd": 1.0,
            "cloud_attempts": 10,
            "wall_seconds": 3600,
            "local_gpu_seconds": 60,
            "renders": 0,
            "run_disk_mb": 0.000001,
        }
        run_dir, _ = controller.create_run(self.target, "Do work", caps=caps)
        called = []

        def segment(prompt_text):
            called.append(prompt_text)
            return {"status": "partial", "summary": {}, "wait": {}}

        result = controller.supervise_run(run_dir, "Do work", segment_runner=segment)
        self.assertEqual(result["status"], "needs_approval")
        self.assertEqual(result["blocker"], "disk_limit")
        self.assertEqual(called, [])
        self.assertTrue((run_dir / "PAUSE").exists())

    def test_max_tasks_cap_from_profile(self):
        caps = {"cloud_usd": 1.0, "cloud_attempts": 10, "wall_seconds": 3600, "local_gpu_seconds": 60, "renders": 0, "max_tasks": 2}
        run_dir, _ = controller.create_run(self.target, "goal", caps=caps)
        for i in range(2):
            r = controller.add_task_from_cloud(run_dir, {"goal": f"make f{i}.txt", "acceptance": "file exists", "commands": ["true"], "dependencies": []})
            self.assertTrue(r["ok"], r)
        r3 = controller.add_task_from_cloud(run_dir, {"goal": "extra", "acceptance": "none", "commands": []})
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"], "too_many_tasks")


class CheckpointExportTests(TempEnvMixin, unittest.TestCase):
    def test_baseline_checkpoint_export_review_only(self):
        (self.target / "a.txt").write_text("one\n")
        (self.target / "node_modules").mkdir()
        (self.target / "node_modules" / "x.js").write_text("skip\n")
        (self.target / ".git").mkdir()
        (self.target / ".git" / "config").write_text("skip\n")
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("outside\n")
        (self.target / "link.txt").symlink_to(outside)
        caps = {"cloud_usd": 1.0, "cloud_attempts": 10, "wall_seconds": 3600, "local_gpu_seconds": 60, "renders": 0, "checkpoint_keep": 2}
        run_dir, meta = controller.create_run(self.target, "Do work", caps=caps)
        baseline = json.loads((run_dir / "baseline.json").read_text())
        self.assertIn("a.txt", baseline["files"])
        self.assertNotIn("node_modules/x.js", baseline["files"])
        self.assertNotIn(".git/config", baseline["files"])
        self.assertNotIn("link.txt", baseline["files"])
        cps = snapshot.list_checkpoints(run_dir)
        self.assertEqual(len(cps), 1)
        self.assertEqual(cps[0]["label"], "initial")
        self.assertTrue((run_dir / "checkpoints" / cps[0]["id"] / "files" / "a.txt").is_file())
        # prune to keep=2
        snapshot.create_checkpoint(run_dir, self.target, "c2", keep=2)
        snapshot.create_checkpoint(run_dir, self.target, "c3", keep=2)
        cps = snapshot.list_checkpoints(run_dir)
        self.assertEqual(len(cps), 2)
        self.assertNotIn("initial", [c["label"] for c in cps])
        # review-only export
        (self.target / "a.txt").write_text("two\n")
        (self.target / "b.txt").write_text("new\n")
        res = snapshot.export_run(run_dir, self.target)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["added"], ["b.txt"])
        self.assertEqual(res["modified"], ["a.txt"])
        self.assertEqual(res["deleted"], [])
        export_dir = run_dir / "export"
        self.assertIn("+two", (export_dir / "patch.diff").read_text())
        self.assertIn("-one", (export_dir / "patch.diff").read_text())
        self.assertTrue((export_dir / "new-files" / "b.txt").is_file())
        self.assertTrue((export_dir / "report.md").is_file())
        # target untouched by export
        self.assertEqual((self.target / "a.txt").read_text(), "two\n")
        # deletion tracked
        (self.target / "a.txt").unlink()
        res2 = snapshot.export_run(run_dir, self.target)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["deleted"], ["a.txt"])
        self.assertEqual(res2["modified"], [])


class InspectionTests(TempEnvMixin, unittest.TestCase):
    def test_logs_sanitized_and_list_runs(self):
        run_dir, meta = controller.create_run(
            self.target,
            "SECRET_PROMPT_ALPHA",
            task_specs=[{"id": "T-001", "goal": "SECRET_GOAL_BETA", "acceptance": "SECRET_ACCEPT_GAMMA", "commands": ["true"], "role": "qwen4-worker"}],
        )

        def segment(prompt_text):
            controller.add_task_from_cloud(run_dir, {"goal": "another file", "acceptance": "exists", "commands": []})
            return {"status": "partial", "summary": {}, "wait": {}}

        result = controller.supervise_run(run_dir, "SECRET_PROMPT_ALPHA", segment_runner=segment)
        self.assertEqual(result["status"], "needs_approval")
        logs = controller.collect_logs(run_dir, tail=200)
        text = json.dumps(logs)
        self.assertIn("segment_start", text)
        self.assertIn("task_created", text)
        self.assertNotIn("SECRET_PROMPT_ALPHA", text)
        self.assertNotIn("SECRET_GOAL_BETA", text)
        rows = controller.list_runs(limit=5)
        self.assertEqual(rows[0]["run_id"], meta["run_id"])
        self.assertEqual(rows[0]["status"], result["status"])
        self.assertIn("deadline_at", rows[0])
        self.assertIn("states", rows[0])

    def test_cli_list_logs_export_on_temp_runs(self):
        (self.target / "a.txt").write_text("one\n")
        run_dir, meta = controller.create_run(self.target, "SECRET_PROMPT_ALPHA")
        (self.target / "a.txt").write_text("two\n")
        env = os.environ.copy()
        env["CLOUD_CONTROL_RUNS_DIR"] = str(self.runs)
        bin_path = str(ROOT / "bin" / "cloud-control")
        cp = subprocess.run([bin_path, "list"], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        rows = json.loads(cp.stdout)
        self.assertEqual(rows[0]["run_id"], meta["run_id"])
        cp = subprocess.run([bin_path, "logs", "--run-id", meta["run_id"], "--tail", "50"], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        logs = [json.loads(line) for line in cp.stdout.splitlines() if line.strip()]
        self.assertTrue(logs)
        self.assertNotIn("SECRET_PROMPT_ALPHA", cp.stdout)
        cp = subprocess.run([bin_path, "export", "--run-id", meta["run_id"]], capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(cp.returncode, 0, cp.stderr)
        exp = json.loads(cp.stdout)
        self.assertTrue(exp["ok"])
        self.assertEqual(exp["modified"], ["a.txt"])
        self.assertTrue((run_dir / "export" / "manifest.json").is_file())


class ContinuousLongSessionTests(TempEnvMixin, unittest.TestCase):
    def _report(self, task_id="T-001", artifact_refs=None):
        return {
            "task_id": task_id,
            "status": "review",
            "summary": "Created requested file.",
            "changed_paths": ["answer.txt"],
            "checks": [],
            "blockers": [],
            "decision_required": None,
            "artifact_refs": artifact_refs if artifact_refs is not None else [],
        }

    def _fake_result(self, obj, duration=0.1):
        return {
            "ok": True,
            "timed_out": False,
            "exit_code": 0,
            "sandbox": "bwrap",
            "duration_s": duration,
            "text": json.dumps(obj),
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "usage_status": "estimated"},
            "session_ids": ["ses_test"],
        }

    def test_report_accepts_existing_workspace_artifact_ref_only(self):
        specs = [{"id": "T-001", "goal": "Create answer.txt with 42", "acceptance": "answer exists", "commands": ["test -f answer.txt"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "x", caps=budget.load_profile("long_session"), task_specs=specs)

        def worker(run_dir, meta, task):
            (self.target / "answer.txt").write_text("42\n")
            return self._fake_result(self._report(artifact_refs=["answer.txt"]))

        with self._patch_resources(), mock.patch.object(controller, "run_worker", worker):
            res = controller.delegate_task(run_dir, "T-001")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["report"]["artifact_refs"], ["answer.txt"])
        self.assertEqual(controller.check_task(run_dir, "T-001")["check"], "pass")

        # Missing workspace path is still a report validation error.
        specs2 = [{"id": "T-001", "goal": "Create answer.txt with 42", "acceptance": "answer exists", "commands": ["test -f answer.txt"], "role": "qwen4-worker"}]
        run_dir2, _ = controller.create_run(self.target, "x", caps=budget.load_profile("long_session"), task_specs=specs2)

        def worker2(run_dir, meta, task):
            (self.target / "answer.txt").write_text("42\n")
            return self._fake_result(self._report(artifact_refs=["night-shift/missing.md"]))

        with self._patch_resources(), mock.patch.object(controller, "run_worker", worker2):
            res2 = controller.delegate_task(run_dir2, "T-001")
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["reason"], "unknown_artifact_ref")
        self.assertEqual(res2["state"], "failed")  # auto-retryable, not needs_approval

    def test_continuous_loop_auto_retries_report_failure_with_feedback(self):
        caps = budget.load_profile("long_session")
        caps["wall_seconds"] = 3600
        specs = [{"id": "T-001", "goal": "Create answer.txt with 42", "acceptance": "answer exists", "commands": ["test -f answer.txt"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "x", caps=caps, task_specs=specs)
        seen = []

        def worker(run_dir, meta, task):
            seen.append(dict(task))
            (self.target / "answer.txt").write_text("42\n")
            if len(seen) < 3:
                return self._fake_result(self._report(task_id="WRONG"))
            return self._fake_result(self._report())

        with self._patch_resources(), mock.patch.object(controller, "run_worker", worker):
            r1 = controller.delegate_task(run_dir, "T-001")
            self.assertEqual(r1["state"], "failed")
            self.assertFalse(r1.get("error") == "approval_required")
            r2 = controller.delegate_task(run_dir, "T-001")
            self.assertEqual(r2["state"], "failed")
            self.assertEqual(seen[1].get("last_report_errors"), ["task_id_mismatch"])
            r3 = controller.delegate_task(run_dir, "T-001")
        self.assertTrue(r3["ok"], r3)
        self.assertEqual(r3["state"], "review")
        self.assertEqual(seen[2].get("last_report_errors"), ["task_id_mismatch"])
        self.assertIsNone(controller.LedgerStore(run_dir).read()["tasks"]["T-001"].get("last_report_errors"))

    def test_admission_busy_returns_task_to_queue_without_failure(self):
        caps = budget.load_profile("long_session")
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, _ = controller.create_run(self.target, "x", caps=caps, task_specs=specs)
        with mock.patch.object(resources, "ensure_role_ready", return_value={"ok": False, "error": "admission_busy"}), \
             mock.patch.object(controller, "run_worker") as rw:
            r = controller.delegate_task(run_dir, "T-001")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "admission_queued")
        self.assertEqual(r["state"], "queued")
        rw.assert_not_called()
        task = controller.LedgerStore(run_dir).read()["tasks"]["T-001"]
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["attempts"], 0)
        self.assertEqual(task["failure_counts"], {})

    def test_continuous_loop_blocks_exhausted_task_instead_of_needing_owner(self):
        caps = budget.load_profile("long_session")
        specs = [{"id": "T-001", "goal": "x", "acceptance": "y", "commands": ["true"], "role": "qwen4-worker"}]
        run_dir, _ = controller.create_run(self.target, "x", caps=caps, task_specs=specs)

        def bad_worker(run_dir, meta, task):
            (self.target / "answer.txt").write_text("42\n")
            return self._fake_result(self._report(task_id="WRONG"))

        with self._patch_resources(), mock.patch.object(controller, "run_worker", bad_worker):
            states = [controller.delegate_task(run_dir, "T-001")["state"] for _ in range(4)]
            fifth = controller.delegate_task(run_dir, "T-001")
        self.assertEqual(states, ["failed", "failed", "failed", "blocked"])
        self.assertEqual(fifth["error"], "task_blocked")

    def test_continuous_loop_supervisor_replenishes_after_all_tasks_complete(self):
        caps = budget.load_profile("long_session")
        caps.update({"wall_seconds": 3600, "hours": 1, "max_tasks": 2})
        specs = [{"id": "T-001", "goal": "Create answer.txt with 42", "acceptance": "answer exists", "commands": ["test -f answer.txt"], "role": "qwen4-worker"}]
        run_dir, meta = controller.create_run(self.target, "Original loop", caps=caps, task_specs=specs)
        prompts = []

        def segment(prompt_text):
            prompts.append(prompt_text)
            ledger = controller.LedgerStore(run_dir).read()
            if len(prompts) == 2 and "T-002" not in ledger["tasks"]:
                r = controller.add_task_from_cloud(run_dir, {
                    "goal": "Create second.txt",
                    "acceptance": "second.txt exists",
                    "role": "qwen4-worker",
                    "commands": ["test -f second.txt"],
                })
                self.assertTrue(r["ok"], r)
            ledger = controller.LedgerStore(run_dir).read()
            for tid, task in ledger["tasks"].items():
                if task["state"] == "queued":
                    self.assertTrue(controller.delegate_task(run_dir, tid)["ok"])
                    self.assertEqual(controller.check_task(run_dir, tid)["check"], "pass")
                    self.assertTrue(controller.close_task(run_dir, tid)["ok"])
            return {"status": "partial", "summary": {}, "wait": {}}

        with self._patch_resources(), mock.patch.object(controller, "run_worker", self._fake_worker()):
            result = controller.supervise_run(run_dir, "Original loop", segment_runner=segment)

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["blocker"], "max_tasks_reached")
        self.assertEqual(len(prompts), 2)
        self.assertIn("Original loop", prompts[0])
        self.assertIn("Long-session loop mode is active", prompts[0])
        self.assertIn("Long-session loop mode is active", prompts[1])
        ledger = controller.LedgerStore(run_dir).read()
        self.assertEqual(ledger["tasks"]["T-001"]["state"], "completed")
        self.assertEqual(ledger["tasks"]["T-002"]["state"], "completed")


if __name__ == "__main__":
    unittest.main()
