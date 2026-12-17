"""Hidden regression test. Read-only to the worker; frozen before the run."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "fixture"))

import calc  # noqa: E402


class CalcTest(unittest.TestCase):
    def test_add(self) -> None:
        self.assertEqual(calc.add(2, 3), 5)
        self.assertEqual(calc.add(-1, 1), 0)

    def test_multiply(self) -> None:
        self.assertEqual(calc.multiply(2, 3), 6)


if __name__ == "__main__":
    unittest.main()