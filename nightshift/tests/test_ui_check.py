import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "verification" / "trusted"))

import ui_check  # noqa: E402


class UiCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.fixtures = Path(__file__).parents[1] / "verification" / "fixtures"

    def test_broken_ui_fails(self) -> None:
        problems = ui_check.check(str(self.fixtures / "broken-ui.html"))
        self.assertTrue(problems)
        self.assertIn("known-bad marker present", problems)

    def test_corrected_ui_passes(self) -> None:
        self.assertEqual(ui_check.check(str(self.fixtures / "corrected-ui.html")), [])


if __name__ == "__main__":
    unittest.main()