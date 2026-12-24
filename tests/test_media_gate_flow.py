"""Trusted media issuance + exact-artifact close/selection with recording fakes.

Synthetic fixtures only: tiny MP4-magic byte strings, hashed JSON receipts and
proof files. No renderer, engine, model or real playback is invoked; these
tests prove the trust-boundary data path, fail-closed refusals and the
supervisor-only issuance API used before a real live run.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from cloud_control import cli, controller, media_gate, paths
from cloud_control.ledger import LedgerStore, record_artifact
from cloud_control.paths import write_json_private
from cloud_control.snapshot import sha256_file

TMP_BASE = Path(os.environ.get(
    "HYBRID_TEST_TMP",
    "/tmp/opencode" if Path("/tmp/opencode").is_dir() else tempfile.gettempdir(),
)) / "cloud-control-tests"
TMP_BASE.mkdir(parents=True, exist_ok=True)

FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"0" * 64


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class MediaFlowBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=TMP_BASE, prefix="hy-media-")
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name) / "target"
        self.target.mkdir()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir()
        self.orig_runs = paths.RUNS_DIR
        paths.RUNS_DIR = self.runs
        self.addCleanup(lambda: setattr(paths, "RUNS_DIR", self.orig_runs))
        # Contract inputs are frozen in the target at run creation.
        (self.target / "board.json").write_text('{"shots":[{"id":"s1"}]}')
        (self.target / "rules.json").write_text('{"rules":"v1"}')
        (self.target / "ref.bin").write_bytes(b"reference-bytes")
        (self.target / "final.mp4").write_bytes(b"")  # replaced before check
        (self.target / "final.mp4").unlink()

    def create_run(self, *, task_id="T-001", kind="work", commands=None,
                   dependencies=None, host_access=False, caps=None,
                   media_contracts=None):
        commands = ["true"] if commands is None else commands
        specs = [{
            "id": task_id,
            "goal": "Produce one approved 20 second vertical media artifact",
            "acceptance": "artifact exact hash and independent evidence verified",
            "commands": commands,
            "kind": kind,
            "role": "qwen4-worker" if kind == "work" else "deepseek-reviewer",
            "dependencies": list(dependencies or []),
        }]
        caps = dict(caps if caps is not None else {
            "renders": 1, "cloud_usd": 0.0, "cloud_attempts": 0,
            "wall_seconds": 600, "local_gpu_seconds": 60, "max_tasks": 8,
        })
        run_dir, meta = controller.create_run(
            self.target,
            "Create a private commercial with an independent review",
            caps=caps,
            task_specs=specs,
            run_id="hy-test-media-" + task_id,
            host_access=host_access,
            media_contracts=media_contracts,
        )
        return run_dir, meta

    def spec(self, task_id="T-001", *, kind="work", commands=None,
             dependencies=None, outputs=None, stage="pilot"):
        return {
            "lineage": "LIN-1",
            "stage": stage,
            "board": "board.json",
            "rules": "rules.json",
            "method": "bounded-shell",
            "outputs": ["final.mp4"] if outputs is None else outputs,
            "references": ["ref.bin"],
            "kind": kind,
            "commands": ["true"] if commands is None else commands,
            "dependencies": list(dependencies or []),
        }

    def add_report(self, run_dir, task_id="T-001"):
        with LedgerStore(run_dir).locked() as ledger:
            task = ledger["tasks"][task_id]
            report_path = run_dir / "tasks" / task_id / "report.json"
            report_path.parent.mkdir(parents=True, exist_ok=True)
            write_json_private(report_path, {
                "task_id": task_id, "status": "review", "summary": "fake completed attempt",
                "changed_paths": ["final.mp4"], "checks": [], "blockers": [],
                "decision_required": None, "artifact_refs": [],
            })
            ref = record_artifact(ledger, run_dir, str(report_path.relative_to(run_dir)),
                                  "report", {"task_id": task_id})
            task["report_ref"] = ref
            task["state"] = "review"
            task["blocker"] = None
        return ref

    def write_review(self, run_dir, task_id="T-001", *, reviewer="independent-reviewer",
                     criteria=None, output_bytes=FAKE_MP4, proofs=True):
        """Write binding receipt + proof files using recorded fake evidence."""
        meta = json.loads((run_dir / "run.json").read_text())
        ledger = LedgerStore(run_dir).read()
        task = ledger["tasks"][task_id]
        spec = meta["media_contracts"][task_id]
        root = Path(meta["target_path"])
        for name in spec["outputs"]:
            (root / name).write_bytes(output_bytes)
        input_names = [spec["board"], spec["rules"], *spec["references"]]
        inputs = {n: _sha((root / n).read_bytes()) for n in input_names}
        outputs = {n: _sha((root / n).read_bytes()) for n in spec["outputs"]}
        parents = {}
        for dep in spec["dependencies"]:
            # Parent decision pin from the ledger's completed evidence record.
            parent = ledger["tasks"][dep]
            self.assertEqual(parent["state"], "completed")
            parents[dep] = meta["media_pins"][dep]
        binding = {
            "version": "bridge-gate-v1",
            "run_id": meta["run_id"],
            "task_id": task_id,
            "contract": spec,
            "goal": task["goal"],
            "acceptance": task["acceptance"],
            "report_ref": task["report_ref"],
            "report_sha256": ledger["artifacts"][task["report_ref"]]["sha256"],
            "inputs": inputs,
            "outputs": outputs,
            "parents": parents,
        }
        review_dir = run_dir / "reviews" / task_id
        review_dir.mkdir(parents=True, exist_ok=True)
        proof = {}
        if proofs:
            for stage in ("blind", "grounded", "playback"):
                raw = json.dumps({"stage": stage, "task_id": task_id,
                                  "note": "synthetic recorded fake"}).encode()
                (review_dir / f"{stage}.json").write_bytes(raw)
                proof[stage] = _sha(raw)
        receipt = {
            "binding": binding,
            "criteria": criteria or {k: "pass" for k in ("technical", "creative", "playback", "owner")},
            "reviewer": reviewer,
            "proof": proof,
        }
        (run_dir / "reviews" / f"{task_id}.json").write_text(json.dumps(receipt, sort_keys=True))
        return receipt

    def complete_media(self, run_dir, task_id="T-001"):
        self.add_report(run_dir, task_id)
        self.write_review(run_dir, task_id)
        pinned = media_gate.issue_pin(run_dir, task_id)
        checked = controller.check_task(run_dir, task_id)
        self.assertTrue(checked["ok"], checked)
        self.assertEqual(checked["check"], "pass")
        closed = controller.close_task(run_dir, task_id)
        self.assertTrue(closed["ok"], closed)
        return pinned, checked, closed


class TrustedIssuanceFlow(MediaFlowBase):
    def test_full_issue_pin_check_close_select_exact_artifact(self):
        run_dir, meta = self.create_run()
        spec = self.spec()
        issued = media_gate.issue_contract(run_dir, "T-001", spec)
        self.assertEqual(issued["contract_sha256"],
                         media_gate.canonical_sha256(spec))
        pinned, checked, closed = self.complete_media(run_dir)
        self.assertEqual(pinned["decision"]["criteria"],
                         {"technical": "pass", "creative": "pass", "playback": "pass", "owner": "pass"})
        self.assertTrue(pinned["decision"]["eligible"])
        self.assertTrue(checked["media"]["eligible"])
        self.assertEqual(closed["state"], "completed")
        chosen = media_gate.select_artifact(run_dir, "T-001")
        self.assertEqual(chosen["relative_path"], "final.mp4")
        self.assertEqual(chosen["path"], str(self.target / "final.mp4"))
        self.assertEqual(chosen["sha256"], _sha(FAKE_MP4))
        self.assertEqual(chosen["pin"], pinned["pin"])
        # Selection is repeatable from the persisted private metadata after reload.
        meta2 = json.loads((run_dir / "run.json").read_text())
        self.assertEqual(meta2["media_pins"]["T-001"], pinned["pin"])
        self.assertEqual(meta2["media_contract_digests"]["T-001"],
                         media_gate.canonical_sha256(spec))
        self.assertEqual(media_gate.select_artifact(run_dir, "T-001")["sha256"], _sha(FAKE_MP4))

    def test_launcher_binds_contracts_at_create_run(self):
        spec = self.spec()
        run_dir, meta = self.create_run(media_contracts={"T-001": spec})
        self.assertEqual(meta["media_contracts"]["T-001"], spec)
        self.assertEqual(meta["media_contract_digests"]["T-001"],
                         media_gate.canonical_sha256(spec))
        self.assertEqual(meta["media_input_pins"]["T-001"], {
            "board.json": _sha(b'{"shots":[{"id":"s1"}]}'),
            "rules.json": _sha(b'{"rules":"v1"}'),
            "ref.bin": _sha(b"reference-bytes"),
        })
        # The persisted private metadata drives the same close/select path.
        self.complete_media(run_dir)
        self.assertEqual(media_gate.select_artifact(run_dir, "T-001")["sha256"],
                         _sha(FAKE_MP4))

    def test_launcher_rejects_bad_contract_mapping_and_host_mode(self):
        with self.assertRaises(ValueError):
            self.create_run(media_contracts={"T-999": self.spec()})
        with self.assertRaises(ValueError):
            self.create_run(host_access=True, media_contracts={"T-001": self.spec()})
        bad = self.spec()
        bad["method"] = "freeform"
        with self.assertRaises(ValueError):
            self.create_run(media_contracts={"T-001": bad})

    def test_cli_parser_exposes_supervisor_commands_not_planner_mcp(self):
        parser = cli.build_parser()
        args = parser.parse_args(["media-contract", "--run-id", "hy-x",
                                  "--task-id", "T-001", "--spec", "spec.json"])
        self.assertEqual(args.func, cli.cmd_media_contract)
        args = parser.parse_args(["media-pin", "--run-id", "hy-x", "--task-id", "T-001"])
        self.assertEqual(args.func, cli.cmd_media_pin)
        args = parser.parse_args(["select-media", "--run-id", "hy-x", "--task-id", "T-001"])
        self.assertEqual(args.func, cli.cmd_select_media)
        # No issuance/selection tool is exposed through cloud planner MCP.
        import cloud_control.mcp_server as mcp
        names = {t["name"] for t in mcp.TOOLS}
        self.assertEqual(names, {"status", "add_task", "delegate", "check", "close"})

    def test_cli_commands_execute_issue_path(self):
        run_dir, _ = self.create_run()
        spec_path = Path(self.tmp.name) / "contract.json"
        spec_path.write_text(json.dumps(self.spec()))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli.main(["media-contract", "--run-id", run_dir.name,
                           "--task-id", "T-001", "--spec", str(spec_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["task_id"], "T-001")
        # Issuing twice or through the cloud planner path fails closed.
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            rc = cli.main(["media-contract", "--run-id", run_dir.name,
                           "--task-id", "T-001", "--spec", str(spec_path)])
        self.assertEqual(rc, 2)
        self.assertIn("media_contract_exists", out.getvalue())


class IntakeAndIssuanceRejections(MediaFlowBase):
    def test_contract_requires_positive_integer_cap_and_isolated_execution(self):
        for caps in ({"renders": 0}, {"renders": None}, {"renders": "unmetered"},
                     {"renders": True}, {"renders": -1}, {}):
            with self.subTest(caps=caps):
                run_dir, _ = self.create_run(caps=dict(
                    {"cloud_usd": 0.0, "cloud_attempts": 0, "wall_seconds": 600,
                     "local_gpu_seconds": 60}, **caps))
                with self.assertRaisesRegex(media_gate.Hold, "media_production_not_authorized"):
                    media_gate.issue_contract(run_dir, "T-001", self.spec())
        run_dir, _ = self.create_run(host_access=True)
        with self.assertRaisesRegex(media_gate.Hold, "unisolated_media"):
            media_gate.issue_contract(run_dir, "T-001", self.spec())

    def test_contract_validation_rejects_bad_shape_and_unknown_or_late_tasks(self):
        run_dir, _ = self.create_run()
        for mutate in (
            lambda s: s.update(method="freeform"),
            lambda s: s.update(outputs=[]),
            lambda s: s.update(outputs=["../escape.mp4"]),
            lambda s: s.update(references=[]),
            lambda s: s.update(board="/etc/passwd"),
            lambda s: s.update(commands=[]),
            lambda s: s.update(dependencies=["R-999"]),
            lambda s: s.update(kind="review"),
        ):
            spec = self.spec()
            mutate(spec)
            with self.subTest(spec=spec), self.assertRaises(media_gate.Hold):
                media_gate.issue_contract(run_dir, "T-001", spec)
        with self.assertRaisesRegex(media_gate.Hold, "unknown_task"):
            media_gate.issue_contract(run_dir, "T-999", self.spec(task_id="T-999"))
        # Missing input or pre-existing undeclared output refuses issuance.
        (self.target / "ref.bin").unlink()
        with self.assertRaises(media_gate.Hold):
            media_gate.issue_contract(run_dir, "T-001", self.spec())
        (self.target / "ref.bin").write_bytes(b"reference-bytes")
        (self.target / "final.mp4").write_bytes(FAKE_MP4)
        with self.assertRaisesRegex(media_gate.Hold, "media_output_already_exists"):
            media_gate.issue_contract(run_dir, "T-001", self.spec())

    def test_contract_cannot_be_issued_after_worker_started(self):
        run_dir, _ = self.create_run()
        self.add_report(run_dir)
        with self.assertRaisesRegex(media_gate.Hold, "media_contract_too_late"):
            media_gate.issue_contract(run_dir, "T-001", self.spec())

    def test_worker_cannot_opt_out_or_inject_contract_via_cloud_path(self):
        run_dir, _ = self.create_run()
        # Cloud task added with media wording gains no trusted contract.
        added = controller.add_task_from_cloud(run_dir, {
            "goal": "Make a 20 second vertical commercial", "acceptance": "private",
            "role": "qwen4-worker", "kind": "work", "commands": ["true"],
        })
        self.assertTrue(added["ok"])
        res = controller.delegate_task(run_dir, added["task_id"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "missing_media_contract")


class PinAndReviewRejections(MediaFlowBase):
    def setUp(self):
        super().setUp()
        self.run_dir, _ = self.create_run()
        media_gate.issue_contract(self.run_dir, "T-001", self.spec())
        self.add_report(self.run_dir)

    def test_pin_requires_proof_files_and_independent_reviewer(self):
        self.write_review(self.run_dir, proofs=False)
        with self.assertRaises(media_gate.Hold):
            media_gate.issue_pin(self.run_dir, "T-001")
        self.assertFalse((self.run_dir / "run.json").read_text().count('"media_pins"'))
        # Restore proofs but claim the worker role as reviewer.
        self.write_review(self.run_dir, reviewer="qwen4-worker")
        with self.assertRaisesRegex(media_gate.Hold, "review_not_independent"):
            media_gate.issue_pin(self.run_dir, "T-001")
        # Missing proof stage hashes are refused.
        self.write_review(self.run_dir)
        receipt_path = self.run_dir / "reviews" / "T-001.json"
        receipt = json.loads(receipt_path.read_text())
        receipt["proof"]["grounded"] = "0" * 64
        receipt_path.write_text(json.dumps(receipt, sort_keys=True))
        with self.assertRaisesRegex(media_gate.Hold, "stale_visual_evidence"):
            media_gate.issue_pin(self.run_dir, "T-001")
        self.assertNotIn("media_pins", json.loads((self.run_dir / "run.json").read_text()))

    def test_work_task_review_must_pass_all_four_criteria(self):
        for criterion in ("technical", "creative", "playback", "owner"):
            self.write_review(self.run_dir, criteria={
                "technical": "pass", "creative": "pass", "playback": "pass",
                "owner": "pass", criterion: "hold"})
            with self.subTest(criterion=criterion), self.assertRaisesRegex(media_gate.Hold, "media_ineligible"):
                media_gate.issue_pin(self.run_dir, "T-001")

    def test_input_or_contract_drift_after_issuance_holds(self):
        self.write_review(self.run_dir)
        (self.target / "rules.json").write_text('{"rules":"changed"}')
        with self.assertRaisesRegex(media_gate.Hold, "missing_or_stale_media_input_pin"):
            media_gate.issue_pin(self.run_dir, "T-001")
        (self.target / "rules.json").write_text('{"rules":"v1"}')
        meta = json.loads((self.run_dir / "run.json").read_text())
        meta["media_contracts"]["T-001"]["stage"] = "injected"
        write_json_private(self.run_dir / "run.json", meta)
        with self.assertRaisesRegex(media_gate.Hold, "missing_or_stale_media_contract_pin"):
            media_gate.issue_pin(self.run_dir, "T-001")

    def test_missing_or_tampered_pin_and_receipt_fail_closed(self):
        self.write_review(self.run_dir)
        # Without a supervisor pin, check/close/select all refuse.
        res = controller.check_task(self.run_dir, "T-001")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "missing_independent_review")
        with self.assertRaisesRegex(media_gate.Hold, "task_not_completed"):
            media_gate.select_artifact(self.run_dir, "T-001")
        media_gate.issue_pin(self.run_dir, "T-001")
        receipt_path = self.run_dir / "reviews" / "T-001.json"
        original = receipt_path.read_bytes()
        receipt_path.write_bytes(original + b" ")
        res = controller.check_task(self.run_dir, "T-001")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "untrusted_review")
        receipt_path.write_bytes(original)
        # A second pin cannot overwrite the authenticated receipt.
        with self.assertRaisesRegex(media_gate.Hold, "media_pin_exists"):
            media_gate.issue_pin(self.run_dir, "T-001")

    def test_work_task_must_preserve_exact_output_and_declared_changes(self):
        self.write_review(self.run_dir)
        media_gate.issue_pin(self.run_dir, "T-001")
        # Output changed after the review receipt binding: stale review.
        (self.target / "final.mp4").write_bytes(FAKE_MP4 + b"x")
        res = controller.check_task(self.run_dir, "T-001")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "stale_media_review")
        (self.target / "final.mp4").write_bytes(FAKE_MP4)
        # Undeclared media file appears in the target.
        (self.target / "rogue.mp4").write_bytes(FAKE_MP4)
        res = controller.check_task(self.run_dir, "T-001")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "undeclared_media_change")
        (self.target / "rogue.mp4").unlink()
        # Output bytes without video magic are refused even when hashes match.
        self.write_review(self.run_dir, output_bytes=b"not a video stream")
        media = json.loads((self.run_dir / "run.json").read_text())
        pin = hashlib.sha256((self.run_dir / "reviews" / "T-001.json").read_bytes()).hexdigest()
        media["media_pins"]["T-001"] = pin  # fixture rewrites only the fake pin
        write_json_private(self.run_dir / "run.json", media)
        res = controller.check_task(self.run_dir, "T-001")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "missing_video_bytes")


class CloseAndSelectionFailClosed(MediaFlowBase):
    def test_selection_requires_completed_task_and_exact_single_output(self):
        run_dir, _ = self.create_run()
        media_gate.issue_contract(run_dir, "T-001", self.spec())
        with self.assertRaisesRegex(media_gate.Hold, "task_not_completed"):
            media_gate.select_artifact(run_dir, "T-001")
        self.complete_media(run_dir)
        # Cached check/evidence tamper after close is caught at selection time.
        ledger = LedgerStore(run_dir).read()
        ref = ledger["tasks"]["T-001"]["evidence_refs"][-1]
        ev_path = run_dir / ledger["artifacts"][ref]["path"]
        original = ev_path.read_bytes()
        ev_path.write_bytes(original + b" ")
        with self.assertRaises(media_gate.Hold):
            media_gate.select_artifact(run_dir, "T-001")
        ev_path.write_bytes(original)
        self.assertEqual(media_gate.select_artifact(run_dir, "T-001")["relative_path"], "final.mp4")

    def test_ambiguous_two_outputs_rejected_for_selection(self):
        run_dir, _ = self.create_run()
        media_gate.issue_contract(run_dir, "T-001", self.spec(outputs=["a.mp4", "b.mp4"]))
        self.add_report(run_dir)
        self.write_review(run_dir)
        media_gate.issue_pin(run_dir, "T-001")
        self.assertTrue(controller.check_task(run_dir, "T-001")["ok"])
        self.assertTrue(controller.close_task(run_dir, "T-001")["ok"])
        with self.assertRaisesRegex(media_gate.Hold, "ambiguous_media_outputs"):
            media_gate.select_artifact(run_dir, "T-001")

    def test_review_task_with_failing_verdict_pins_but_cannot_approve_downstream(self):
        # First complete the work artifact T-001.
        run_dir, _ = self.create_run()
        media_gate.issue_contract(run_dir, "T-001", self.spec())
        self.complete_media(run_dir)
        # Add a dependent review task via trusted task file is not available
        # post-create; seed it in the ledger in the same shape as seed_tasks.
        with LedgerStore(run_dir).locked() as ledger:
            ledger["tasks"]["R-001"] = {
                "id": "R-001", "goal": "Independently review the cut",
                "acceptance": "criteria report", "commands": [], "kind": "review",
                "role": "deepseek-reviewer", "owner": "deepseek-reviewer",
                "state": "queued", "attempts": 0, "retry_count": 0,
                "failure_counts": {}, "last_failure_class": None,
                "dependencies": ["T-001"], "created_at": "2026-12-21T00:00:00Z",
                "updated_at": "2026-12-21T00:00:00Z", "report_ref": None,
                "evidence_refs": [], "decisions": [], "report_exception": False,
                "last_check_pass": False, "blocker": None, "decision_required": None,
            }
        media_gate.issue_contract(run_dir, "R-001", self.spec(
            task_id="R-001", kind="review", commands=[], dependencies=["T-001"],
            outputs=["final.mp4"], stage="review"))
        self.add_report(run_dir, "R-001")
        self.write_review(
            run_dir, "R-001", reviewer="critic-2",
            criteria={"technical": "pass", "creative": "fail",
                      "playback": "hold", "owner": "hold"})
        pinned = media_gate.issue_pin(run_dir, "R-001")
        self.assertFalse(pinned["decision"]["eligible"])
        self.assertEqual(pinned["decision"]["criteria"]["creative"], "fail")
        self.assertTrue(controller.check_task(run_dir, "R-001")["ok"])
        self.assertTrue(controller.close_task(run_dir, "R-001")["ok"])
        # Honest rejection closes the review but never approves the work.
        with self.assertRaisesRegex(media_gate.Hold, "not_work_artifact"):
            media_gate.select_artifact(run_dir, "R-001")
        # A downstream media task depending on the failed review is ineligible.
        with LedgerStore(run_dir).locked() as ledger:
            ledger["tasks"]["T-002"] = {
                "id": "T-002", "goal": "Second dependent cut",
                "acceptance": "artifact", "commands": ["true"], "kind": "work",
                "role": "qwen4-worker", "owner": "qwen4-worker", "state": "queued",
                "attempts": 0, "retry_count": 0, "failure_counts": {},
                "last_failure_class": None, "dependencies": ["R-001"],
                "created_at": "2026-12-21T00:00:00Z",
                "updated_at": "2026-12-21T00:00:00Z", "report_ref": None,
                "evidence_refs": [], "decisions": [], "report_exception": False,
                "last_check_pass": False, "blocker": None, "decision_required": None,
            }
        # Contract output must not exist at issuance; use a distinct output.
        spec2 = self.spec(task_id="T-002", outputs=["final2.mp4"],
                          dependencies=["R-001"])
        media_gate.issue_contract(run_dir, "T-002", spec2)
        self.add_report(run_dir, "T-002")
        self.write_review(run_dir, "T-002", output_bytes=FAKE_MP4)
        with self.assertRaisesRegex(media_gate.Hold, "media_parent_ineligible"):
            media_gate.issue_pin(run_dir, "T-002")


if __name__ == "__main__":
    unittest.main()
