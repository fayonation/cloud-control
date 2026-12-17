import tempfile
import unittest
from pathlib import Path

from nightshift.clean import Cleaner
from nightshift.paths import LabPaths


class CleanTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = LabPaths(self.tmp.name)
        self.paths.ensure()
        self.run = self.paths.run("r1")
        self.run.mkdir(parents=True)
        (self.run / "report.md").write_text("x\n")
        self.cleaner = Cleaner(self.paths)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_preview_lists_lab_resources(self) -> None:
        preview = self.cleaner.preview()
        self.assertTrue(any(item["path"] == str(self.run) for item in preview["resources"]))

    def test_requires_confirmation(self) -> None:
        with self.assertRaises(PermissionError):
            self.cleaner.clean([str(self.run)], False, confirm=False)

    def test_requires_selection(self) -> None:
        with self.assertRaises(PermissionError):
            self.cleaner.clean(None, False, confirm=True)

    def test_removes_only_selected(self) -> None:
        other = self.paths.run("r2")
        other.mkdir(parents=True)
        token = self.cleaner.preview([str(self.run)])['token']
        result = self.cleaner.clean([str(self.run)], False, confirm=True, token=token)
        self.assertEqual((Path(result['recovered_to'][0]) / 'report.md').read_text(), 'x\n')
        self.assertFalse(self.run.exists())
        self.assertTrue(other.exists())
        self.assertEqual(result["count"], 1)

    def test_bad_selection_or_missing_preview(self):
        link = self.paths.run('alias')
        link.symlink_to(self.run)
        for path in (link, self.paths.runs, self.paths.root, self.run):
            with self.assertRaises(PermissionError):
                self.cleaner.clean([str(path)], False, True)
        self.assertTrue(self.run.exists())


if __name__ == "__main__":
    unittest.main()
