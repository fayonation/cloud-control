import tempfile
import unittest
from pathlib import Path

from nightshift.watchdog import Watchdog, WatchdogConfig


class WatchdogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.source = Path(self.tmp.name) / "source"
        self.source.mkdir()
        (self.source / "a.py").write_text("x = 1\n")
        self.evidence = Path(self.tmp.name) / "evidence"
        self.evidence.mkdir()
        (self.evidence / "b.json").write_text("{}\n")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_progress_resets(self) -> None:
        watch = Watchdog(WatchdogConfig(inactivity_s=3600))
        self.assertIsNone(watch.observe(str(self.source), str(self.evidence)))
        self.assertIsNone(watch.stalled())

    def test_repeated_signature(self) -> None:
        watch = Watchdog(WatchdogConfig(inactivity_s=3600, repeated_signature_limit=2))
        self.assertIsNone(watch.observe(str(self.source), str(self.evidence), signature="x"))
        self.assertIn("repeated", watch.observe(str(self.source), str(self.evidence), signature="x"))

    def test_reasoning_without_action(self) -> None:
        watch = Watchdog(WatchdogConfig(inactivity_s=3600, reasoning_without_action_limit=2))
        self.assertIsNone(watch.observe(str(self.source), str(self.evidence), reasoning=True))
        self.assertIn("reasoning", watch.observe(str(self.source), str(self.evidence), reasoning=True))

    def test_inactivity(self) -> None:
        watch = Watchdog(WatchdogConfig(inactivity_s=0))
        self.assertIn("inactivity", watch.stalled())


if __name__ == "__main__":
    unittest.main()