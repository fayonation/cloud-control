import tempfile
import unittest
from pathlib import Path

from nightshift.checkpoint import CheckpointStore
from nightshift.paths import LabPaths


class CheckpointTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = LabPaths(self.tmp.name)
        self.paths.ensure()
        self.workspace = self.paths.run_workspace("r1")
        self.workspace.mkdir(parents=True)
        (self.workspace / "a.py").write_text("x = 1\n")
        self.store = CheckpointStore(self.paths, "r1", keep=2)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_create_latest_restore(self) -> None:
        meta = self.store.create("T1", self.workspace, {"task": "T1"})
        self.assertEqual(meta["label"], "T1")
        self.assertIn("a.py", meta["manifest"])
        latest = self.store.latest()
        self.assertEqual(latest["id"], meta["id"])
        (self.workspace / "a.py").write_text("x = 2\n")
        self.store.restore(meta["id"], self.workspace)
        self.assertEqual((self.workspace / "a.py").read_text(), "x = 1\n")

    def test_prune(self) -> None:
        for index in range(3):
            self.store.create(f"T{index}", self.workspace, {})
        stamps = [p for p in self.store.dir.iterdir() if (p / "meta.json").is_file()]
        self.assertLessEqual(len(stamps), 2)

    def test_linked_restore_target_is_refused(self):
        meta = self.store.create('before', self.workspace, {})
        sentinel = self.workspace.parent / 'sentinel'
        (self.workspace / 'a.py').rename(sentinel)
        sentinel.write_text('safe')
        (self.workspace / 'a.py').symlink_to(sentinel)
        with self.assertRaises(PermissionError):
            self.store.restore(meta['id'], self.workspace)
        self.assertEqual(sentinel.read_text(), 'safe')


if __name__ == "__main__":
    unittest.main()
