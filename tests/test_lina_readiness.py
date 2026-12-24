import json
from pathlib import Path
import unittest

from cloud_control import media_gate, report
from scripts.lina_preflight import manifest_faults


class Readiness(unittest.TestCase):
    def test_conflicting_or_partial_report(self):
        good = json.dumps(dict(task_id="x", status="review", summary="ok", changed_paths=[],
                               checks=[], blockers=[], decision_required=None, artifact_refs=[]))
        for raw in ('{"status":"blocked"}' + good, '{"nested":' + good,
                    '{"status":"failed",' + good[1:], good.replace('"review"', '[]')):
            self.assertFalse(report.validate_report(raw, {"id": "x"}, {}, Path("."))["ok"])

    def test_pilot_requires_bounded_cap(self):
        task = dict(id="x", goal="Make a 20 second commercial", acceptance="private",
                    commands=["check"], kind="work", dependencies=[])
        spec = dict(lineage="a", stage="pilot", board="b", rules="r", method="bounded-shell",
                    outputs=["a.mp4"], references=["p"], **task)
        meta = dict(media_contracts={"x": spec})
        self.assertTrue(media_gate.scoped({}, task))
        for cap in (None, "unmetered", True, 0, -1):
            with self.assertRaisesRegex(media_gate.Hold, "media_production_not_authorized"):
                media_gate.contract(dict(meta, caps={"renders": cap}), task)
        self.assertEqual(media_gate.contract(dict(meta, caps={"renders": 1}), task), spec)

    def test_edit_boundaries(self):
        cuts = [dict(kind="clip", path=f"{i}.mp4", start_frame=i*51, end_frame=(i+1)*51)
                for i in range(8)]
        cuts.append(dict(kind="endcard", start_frame=408, end_frame=480))
        m = dict(segments=cuts, voice_lines=[{"text": "Beldi Wellness dot com", "start": 17}],
                 captions=[dict(start=17, end=20, text="beldiwellness.com", persistent_cta=True)],
                 overlay_masks={str(i): {"platform": [[0, 0, 1080, 90]]} for i in range(408, 480)})
        self.assertEqual(manifest_faults(m), [])
        del m["overlay_masks"]["479"]
        self.assertEqual(manifest_faults(m), ["missing_cta_masks"])
        cuts[1]["path"] = cuts[0]["path"]
        self.assertIn("need_7_to_9_distinct_clips_plus_one_pack", manifest_faults(m))
