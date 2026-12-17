import os
import tempfile
import unittest
from pathlib import Path

from nightshift.import_export import (
    SourceSelection,
    export_run,
    import_source,
    manifest,
    scan_secrets,
)
from nightshift.paths import LabPaths


class ImportExportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = LabPaths(Path(self.tmp.name) / 'lab')
        self.paths.ensure()
        self.source = Path(self.tmp.name) / "src"
        (self.source / "pkg").mkdir(parents=True)
        (self.source / "pkg" / "a.py").write_text("print('a')\n")
        (self.source / "README.md").write_text("readme\n")
        (self.source / ".env").write_text("API_KEY=abcdefghijklmnop\n")
        (self.source / ".git").mkdir()
        (self.source / ".git" / "HEAD").write_text("ref\n")
        os.symlink(Path(self.tmp.name) / 'absent', self.source / "escape")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_import_filters(self) -> None:
        record = import_source(self.paths, "r1", SourceSelection(source=str(self.source)))
        self.assertEqual(record["copied"], 2)
        rejected = {item["path"] for item in record["rejected"]}
        self.assertIn(".env", rejected)
        self.assertIn("escape", rejected)
        workspace = self.paths.run_workspace("r1")
        self.assertFalse((workspace / ".git").exists())
        self.assertFalse((workspace / ".env").exists())
        self.assertTrue((workspace / "pkg" / "a.py").is_file())

    def test_export(self) -> None:
        import_source(self.paths, "r1", SourceSelection(source=str(self.source)))
        workspace = self.paths.run_workspace("r1")
        (workspace / "pkg" / "a.py").write_text("print('b')\n")
        (workspace / "new.txt").write_text("new\n")
        (workspace / "README.md").unlink()
        summary = export_run(self.paths, "r1")
        self.assertEqual(summary["added"], ["new.txt"])
        self.assertEqual(summary["modified"], ["pkg/a.py"])
        self.assertEqual(summary["deleted"], ["README.md"])
        out = self.paths.run_export("r1")
        self.assertIn("print('b')", (out / "patch.diff").read_text())
        self.assertTrue((out / "new-files" / "new.txt").is_file())

    def test_original_unchanged(self) -> None:
        before = manifest(self.source)
        import_source(self.paths, "r1", SourceSelection(source=str(self.source)))
        self.assertEqual(manifest(self.source), before)

    def test_secret_scan(self) -> None:
        self.assertTrue(scan_secrets(self.source / ".env"))
        self.assertFalse(scan_secrets(self.source / "README.md"))


if __name__ == "__main__":
    unittest.main()
