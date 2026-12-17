import unittest
import tempfile
import shutil
from unittest.mock import patch

from nightshift.doctor import Doctor
from nightshift.paths import LabPaths


class DoctorTest(unittest.TestCase):
    def test_private_launchers_discovered_not_executed(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = LabPaths(tmp)
            for rel in ('.opencode/bin/opencode', '.local/bin/pi'):
                binary = paths.root / rel
                binary.parent.mkdir(parents=True)
                binary.write_text('fixture')
                binary.chmod(0o700)
            doctor = Doctor(paths)
            with patch('nightshift.doctor.Path.home', return_value=paths.root), \
                    patch('nightshift.doctor._run') as invoke:
                doctor._probe_harnesses()
                invoke.assert_not_called()
            harnesses = [p for p in doctor.probes if p.name.startswith('harness:')]
            self.assertEqual(len(harnesses), 2)
            for probe in harnesses:
                self.assertEqual(probe.status, 'ok')
                self.assertFalse(probe.evidence['isolated'])
                self.assertFalse(probe.evidence['flags_verified'])
            self.assertEqual(doctor.probes[-1].status, 'blocked')

    def test_runtime_requires_limits_and_skips_them_if_namespace_fails(self):
        with tempfile.TemporaryDirectory() as tmp, patch('nightshift.doctor._which', return_value=None), \
                patch('nightshift.doctor._run', return_value=(1, 'fixture')), \
                patch('nightshift.doctor.Path.home', return_value=LabPaths(tmp).root), \
                patch('nightshift.doctor.Sandbox') as sandbox:
            paths = LabPaths(tmp)
            shutil.copytree(LabPaths().config, paths.config)
            backend = sandbox.return_value.backends[0]
            backend.name = 'bwrap'
            backend.detail = 'fixture'
            backend.verified = False
            doctor = Doctor(paths)
            self.assertNotEqual(doctor.run(runtime=True)['exit_code'], 0)
            sandbox.return_value.canary.assert_called_once_with(backend)
            def no_scope(b, scoped=False):
                b.verified = not scoped
                b.detail = 'fixture'
            sandbox.return_value.canary.side_effect = no_scope
            report = doctor.run(runtime=True)
            self.assertEqual(report['isolation'], 'verified')
            self.assertEqual(report['worker_limits'], 'unverified')
            self.assertEqual(report['exit_code'], 3)
            self.assertEqual(report['ai_submission'], 'blocked')

    def test_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch('nightshift.doctor._which', return_value=None), \
                patch('nightshift.doctor._run', return_value=(1, 'fixture')), \
                patch('nightshift.doctor.shutil.which', return_value=None), \
                patch('nightshift.doctor.Path.home', return_value=LabPaths(tmp).root):
            paths = LabPaths(tmp)
            shutil.copytree(LabPaths().config, paths.config)
            report = Doctor(paths).run()
        self.assertNotEqual(report['exit_code'], 0)
        self.assertIn(report["isolation"], ("verified", "unverified", "blocked"))
        self.assertEqual(
            report["exit_code"],
            {"verified": 0, "unverified": 3, "blocked": 2}[report["isolation"]],
        )
        self.assertTrue(report["probes"])
        names = {probe["name"] for probe in report["probes"]}
        self.assertIn("inference-endpoint", names)
        self.assertIn("model:deepseek", names)


if __name__ == "__main__":
    unittest.main()
