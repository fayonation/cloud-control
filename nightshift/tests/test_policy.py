import json
import shutil
import tempfile
import unittest
from pathlib import Path

from nightshift.paths import LabPaths
from nightshift.policy import Policy


class PolicyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = LabPaths(self.tmp.name)
        self.paths.ensure()
        shutil.copytree(Path(__file__).parents[1] / "policy", self.paths.policy)
        self.policy = Policy(self.paths)
        self.workspace = str(self.paths.runs / "r1" / "workspace")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_protected_paths_denied(self) -> None:
        for target in ("/etc/passwd", "/home/example/.ssh/id_rsa", "/usr/bin/python3"):
            self.assertEqual(self.policy.decide("write", target, workspace=self.workspace).verdict, "deny")

    def test_outside_workspace_denied(self) -> None:
        decision = self.policy.decide("write", "/tmp/elsewhere", workspace=self.workspace)
        self.assertEqual(decision.verdict, "deny")
        self.assertEqual(decision.boundary, "sandbox")

    def test_git_write_denied(self) -> None:
        self.assertEqual(self.policy.decide("git", argv=["commit"]).verdict, "deny")
        self.assertEqual(self.policy.decide("git", argv=["diff"]).verdict, "allow")

    def test_bulk_delete_denied(self) -> None:
        self.assertEqual(self.policy.decide("delete", argv=["x"] * 51).verdict, "deny")

    def test_inside_workspace_allowed(self) -> None:
        target = str(Path(self.workspace) / "src" / "a.py")
        self.assertEqual(self.policy.decide("write", target, workspace=self.workspace).verdict, "allow")

    def test_audit_written(self) -> None:
        self.policy.decide("write", "/etc/x", workspace=self.workspace)
        lines = self.policy.audit_path.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["decision"]["verdict"], "deny")


if __name__ == "__main__":
    unittest.main()