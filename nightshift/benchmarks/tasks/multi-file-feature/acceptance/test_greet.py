"""Hidden acceptance for the multi-file feature. Frozen before the run."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "fixture"))

from app import greet, main  # noqa: E402


class GreetTest(unittest.TestCase):
    def test_greet(self) -> None:
        self.assertEqual(greet("Ada"), "Hello, Ada!")

    def test_main_uses_greet(self) -> None:
        self.assertEqual(main(), "Hello, Ada!")


if __name__ == "__main__":
    unittest.main()