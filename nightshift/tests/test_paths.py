import os
import tempfile
import unittest
from pathlib import Path

from nightshift.paths import (
    ContainmentError,
    LabPaths,
    atomic_write,
    is_within,
    require_within,
    safe_relative,
    sha256_file,
    validate_run_id,
)


class PathsTest(unittest.TestCase):
    def test_within(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(is_within(Path(root) / "a" / "b", root))
            self.assertFalse(is_within("/etc/passwd", root))

    def test_require_within_escapes(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ContainmentError):
                require_within("/etc", root)

    def test_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            outside = tempfile.mkdtemp()
            os.symlink(outside, Path(root) / "link")
            with self.assertRaises(ContainmentError):
                require_within(Path(root) / "link" / "x", root)

    def test_safe_relative(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            self.assertTrue(str(safe_relative(root, "a/b")))
            for bad in ("/etc/passwd", "../x", "a/../x"):
                with self.assertRaises(ContainmentError):
                    safe_relative(root, bad)

    def test_run_id(self) -> None:
        self.assertEqual(validate_run_id("run-1_a"), "run-1_a")
        for bad in ("", "../x", "a/b", "x" * 70):
            with self.assertRaises(ContainmentError):
                validate_run_id(bad)

    def test_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "x.json"
            atomic_write(target, '{"a": 1}')
            self.assertEqual(sha256_file(target), sha256_file(target))
            self.assertEqual(target.read_text(), '{"a": 1}')
            self.assertEqual([p.name for p in Path(root).iterdir()], ["x.json"])

    def test_lab_paths(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            paths = LabPaths(root)
            self.assertEqual(paths.run("r1"), Path(root) / "runs" / "r1")
            self.assertEqual(paths.run_workspace("r1"), Path(root) / "runs" / "r1" / "workspace")


if __name__ == "__main__":
    unittest.main()