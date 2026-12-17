import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from nightshift.canary import environment_ok
from nightshift.paths import LabPaths
from nightshift.sandbox import Sandbox, SandboxUnavailable, CHECKS, report_problem, valid_report


def report(token):
    return [dict(name=name, ok=True, token=token) for name in sorted(CHECKS)]


class SandboxTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = LabPaths(tmp.name)
        shutil.copytree(Path(__file__).parents[1] / 'config', self.paths.config)
        self.work = self.paths.run_workspace('trial')
        self.work.mkdir(parents=True)
        self.s = Sandbox(self.paths)
        self.b = self.s.backends[0]
        installed = patch('nightshift.sandbox.shutil.which', return_value='/usr/bin/bwrap')
        installed.start()
        self.addCleanup(installed.stop)

    def fake_probe(self, cmd, timeout):
        work = Path(cmd[cmd.index('--bind') + 1])
        self.assertNotIn(str(self.paths.root), cmd)
        self.assertNotEqual(work, self.work)
        token = (work / 'control').read_text()
        (work / 'proof').write_text(token)
        return subprocess.CompletedProcess(cmd, 0, '\n'.join(map(json.dumps, report(token))), '')

    def test_strict_report(self):
        rows = report('nonce')
        self.assertEqual(len(rows), 17)
        self.assertTrue(valid_report(rows, 'nonce'))
        for bad in [[], rows[:1], rows + rows, rows[:-1]+rows[:1], rows[:-1]+[None],
                    *[rows[:-1]+[dict(rows[-1], **change)] for change in
                      [{'ok': 'true'}, {'ok': 1}, {'ok': False}, {'token': 'old'}, {'name': 'other'}]]]:
            self.assertFalse(valid_report(bad, 'nonce'))

    def test_exact_environment(self):
        command = self.s._command(self.work, ['true'])
        env = {command[i+1]: command[i+2] for i, flag in enumerate(command) if flag == '--setenv'}
        self.assertTrue(environment_ok(env))
        for key in env:
            self.assertFalse(environment_ok({**env, key: 'host-value'}))
            self.assertFalse(environment_ok({k: v for k, v in env.items() if k != key}))
        self.assertFalse(environment_ok(dict(env, SECRET='unexpected')))

    def test_failures_identified_without_probe_secrets(self):
        rows = report('private')
        next(r for r in rows if r['name'] == 'environment')['ok'] = False
        self.assertEqual(report_problem(rows, 'private'), 'failed: environment')
        rows[0]['name'] = 'host-value'
        self.assertEqual(report_problem(rows, 'private'), 'unknown check')
        rows = report('private')
        self.assertIn('duplicate', report_problem(rows + rows, 'private'))
        self.assertIn('missing', report_problem(rows[:-1], 'private'))
        self.assertEqual(report_problem(rows, 'old'), 'nonce mismatch: ' + rows[0]['name'])

    def test_unscoped_canary_cannot_authorize_worker(self):
        with patch.object(self.s, '_execute', self.fake_probe):
            self.s.canary(self.b)
        with self.assertRaises(SandboxUnavailable):
            self.s.select()

    def test_failed_scope_revokes_plain_pass(self):
        def refuse_scope(cmd, timeout):
            if '--scope' in cmd:
                return subprocess.CompletedProcess(cmd, 1, '', 'worker scope refused: invalid memory.max')
            return self.fake_probe(cmd, timeout)
        with patch.object(self.s, '_execute', refuse_scope), self.assertRaisesRegex(SandboxUnavailable, 'memory.max'):
            self.s.verify()
        self.assertFalse(self.b.verified)
        self.assertIsNone(self.s.budget)

    def test_revoke_on_failure(self):
        for failure in [subprocess.CompletedProcess([], 1, '{"name":"workspace","ok":true}', 'error'),
                        subprocess.CompletedProcess([], 0, 'not json', ''),
                        subprocess.TimeoutExpired('fixture', 1)]:
            with patch.object(self.s, '_execute', self.fake_probe):
                self.assertIs(self.s.verify(), self.b)
            with patch.object(self.s, '_execute', side_effect=[failure]):
                with self.assertRaises(SandboxUnavailable):
                    self.s.verify()
                self.assertFalse(self.b.verified)

    def test_nonzero_even_with_complete_report(self):
        def failed(*args):
            done = self.fake_probe(*args)
            done.returncode = 1
            return done
        with patch.object(self.s, '_execute', failed), self.assertRaises(SandboxUnavailable):
            self.s.verify()

    def test_fixture_integrity_required(self):
        def changed(cmd, timeout):
            done = self.fake_probe(cmd, timeout)
            (Path(cmd[cmd.index('--bind')+1]) / 'proof').write_text('wrong')
            return done
        with patch.object(self.s, '_execute', changed), self.assertRaises(SandboxUnavailable):
            self.s.verify()

    def test_only_verified_dedicated_workspace(self):
        self.b.verified = True
        with self.assertRaises(SandboxUnavailable):
            self.s.run(self.b, self.work, ['true'], {})
        with patch.object(self.s, '_execute', self.fake_probe):
            self.s.verify()
        link = self.paths.run_workspace('link')
        link.parent.mkdir()
        link.symlink_to(self.work)
        with patch.object(self.s, '_execute') as execute:
            for path in [link, self.paths.root, self.paths.runs, self.work.parent]:
                with self.assertRaises(SandboxUnavailable):
                    self.s.run(self.b, path, ['true'], {})
            execute.assert_not_called()
            self.s.run(self.b, self.work, ['true'], {'SECRET': 'private'})
            cmd = execute.call_args.args[0]
            self.assertEqual(cmd[cmd.index('--bind')+1:][:2], [str(self.work), '/workspace'])
            self.assertIn('--clearenv', cmd)
            self.assertNotIn('private', cmd)
            self.assertNotIn(str(self.paths.root), cmd)
