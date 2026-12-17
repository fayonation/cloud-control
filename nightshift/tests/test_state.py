import tempfile
import unittest

from nightshift.paths import LabPaths
from nightshift.state import Task, TaskState


class StateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = LabPaths(self.tmp.name)
        self.paths.ensure()
        self.state = TaskState(self.paths, "r1")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_add_update_eligible(self) -> None:
        self.state.add(Task("T1", "first", ("R1",), ("pytest",)))
        self.state.add(Task("T2", "second"))
        self.assertEqual(len(self.state.eligible()), 2)
        self.state.update("T1", status="passed", evidence=["ok"])
        self.assertEqual(self.state.eligible(), [self.state.load()[1]])
        self.assertFalse(self.state.all_passed())
        self.state.update("T2", status="passed")
        self.assertTrue(self.state.all_passed())

    def test_attempts_limit(self) -> None:
        self.state.add(Task("T1", "first", attempts=3))
        self.assertEqual(self.state.eligible(max_attempts=3), [])

    def test_resume_skips_passed(self) -> None:
        self.state.add(Task("T1", "first", status="passed"))
        self.state.add(Task("T2", "second", status="failed"))
        self.assertEqual([task.id for task in self.state.resume()], ["T2"])

    def test_duplicate_rejected(self) -> None:
        self.state.add(Task("T1", "first"))
        with self.assertRaises(ValueError):
            self.state.add(Task("T1", "again"))

    def test_snapshot_matches_jsonl(self) -> None:
        self.state.add(Task("T1", "first"))
        self.assertTrue(self.state.snapshot.is_file())
        self.assertIn("T1", self.state.snapshot.read_text())


if __name__ == "__main__":
    unittest.main()