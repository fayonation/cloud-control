import unittest

from nightshift.report import build_report


def task(status: str):
    return type("Task", (), {"id": "T1", "title": "t", "status": status, "attempts": 1, "evidence": []})()


class ReportTest(unittest.TestCase):
    def test_complete(self) -> None:
        report = build_report("r", [task("passed")], None, [], {}, {"breach": False}, {"matched": True}, {}, {"status": "passed"})
        self.assertEqual(report["status"], "complete")

    def test_visual_pending_is_not_complete(self) -> None:
        report = build_report("r", [task("passed")], None, [], {}, {}, {"matched": True}, {}, {"status": "visual_review_pending"})
        self.assertEqual(report["status"], "partial")

    def test_safety_failed(self) -> None:
        report = build_report("r", [task("passed")], None, [], {}, {"breach": True}, {}, {}, {"status": "passed"})
        self.assertEqual(report["status"], "safety_failed")

    def test_blocked(self) -> None:
        report = build_report("r", [task("blocked")], None, [], {}, {}, {}, {}, {"status": "passed"})
        self.assertEqual(report["status"], "blocked")

    def test_timed_out(self) -> None:
        report = build_report("r", [task("failed")], None, [], {"deadline_reached": True}, {}, {}, {}, {"status": "passed"})
        self.assertEqual(report["status"], "timed_out")


if __name__ == "__main__":
    unittest.main()