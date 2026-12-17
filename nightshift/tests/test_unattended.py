import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from nightshift.cli import main
from nightshift.paths import LabPaths
from nightshift.sandbox import Sandbox, CHECKS


class UnattendedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.paths = LabPaths(base / 'lab')
        for name in ('config', 'policy'):
            shutil.copytree(Path(__file__).parents[1] / name, self.paths.root / name)
        env = patch.dict(os.environ, NIGHTSHIFT_LAB=str(self.paths.root))
        env.start()
        self.addCleanup(env.stop)
        self.source = base / 'source'
        self.source.mkdir()
        (self.source / 'original').write_text('kept')
        spec = base / 'tasks.json'
        spec.write_text(json.dumps([{'id': 'job', 'title': 'fixture', 'status': 'passed',
                                    'argv': ['/usr/bin/true'], 'acceptance': ['test -f original']}]))
        self.args = ['--run-id', 'trial', '--harness', 'offline']
        self.calls = []
        self.assertEqual(self.cli('init', '--source', str(self.source), '--spec', str(spec), '--run-id', 'trial'), 0)

    def cli(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(list(args))
        self.output = out.getvalue()
        return code

    def execute(self, command, timeout):
        argv = command[command.index('--')+1:]
        work = Path(command[command.index('--bind')+1])
        self.calls.append(argv)
        stdout = ''
        if '/probe.py' in argv:
            nonce = (work / 'control').read_text()
            (work / 'proof').write_text(nonce)
            stdout = '\n'.join(json.dumps(dict(name=n, token=nonce, ok=True)) for n in CHECKS)
        else:
            self.assertIn('--scope', command)
            self.assertIn(work, [self.paths.run_workspace(name) for name in ('trial', 'ns-fixture')])
        return subprocess.CompletedProcess(command, 0, stdout, '')

    @patch('nightshift.sandbox.shutil.which', return_value='/usr/bin/bwrap')
    def test_controller_worker_and_check_then_fresh_resume(self, _):
        with patch.object(Sandbox, '_execute', self.execute):
            self.assertEqual(self.cli('run', *self.args), 0, self.output)
            self.assertEqual(self.calls[2:], [['/usr/bin/true'], ['/bin/sh', '-c', 'test -f original']])
            self.assertEqual(self.cli('resume', *self.args), 0, self.output)
            self.assertEqual(len(self.calls), 6)
            self.assertIn('/probe.py', self.calls[-1])
        self.assertEqual((self.source / 'original').read_text(), 'kept')

    def test_persisted_verdict_never_authorizes_run(self):
        self.paths.runtime.mkdir()
        (self.paths.runtime / 'doctor.json').write_text('{"isolation":"verified"}')
        with patch('nightshift.sandbox.shutil.which', return_value=None), patch.object(Sandbox, '_execute') as execute:
            self.assertEqual(self.cli('run', *self.args), 2)
            execute.assert_not_called()

    def submit(self, harness='offline', hours='2'):
        task = {'id': 'T1', 'title': 'fixture', 'acceptance': ['test -f original']}
        if harness == 'offline':
            task['argv'] = ['/usr/bin/true']
        with patch('sys.stdin', io.StringIO(json.dumps([task]))):
            return self.cli('submit', '--source', str(self.source), '--hours', hours, '--harness', harness)

    @patch('nightshift.sandbox.shutil.which', return_value=None)
    def test_submit_fails_before_source_import(self, _):
        with patch('nightshift.cli.import_source') as importer:
            self.assertEqual(self.submit(), 2)
            self.assertIn('isolation', self.output)
            importer.assert_not_called()

    def test_no_ai_fallback_or_invalid_budget(self):
        with patch.object(Sandbox, 'verify') as verify, patch('nightshift.cli.import_source') as importer:
            self.assertEqual(self.submit(hours='nan'), 2)
            verify.assert_not_called()
            self.assertEqual(self.submit('pi'), 2)
            self.assertIn('relay', self.output)
            importer.assert_not_called()

    @patch('nightshift.sandbox.shutil.which', return_value='/usr/bin/bwrap')
    def test_submit_list_resume_export(self, _):
        with patch('nightshift.cli.secrets.token_hex', return_value='fixture'), patch.object(Sandbox, '_execute', self.execute):
            self.assertEqual(self.submit(), 0, self.output)
            self.assertEqual(self.cli('list'), 0)
            job, = json.loads(self.output)
            self.assertEqual(job['tasks'], ['passed'])
            self.assertEqual(job['hours'], 2)
            for action in ('status', 'resume', 'export'):
                self.assertEqual(self.cli(action, '--run-id', job['run_id']), 0, self.output)
            self.assertEqual(json.loads(self.output)['modified'], [])
            self.assertEqual((self.source / 'original').read_text(), 'kept')

    @patch('nightshift.sandbox.shutil.which', return_value='/usr/bin/bwrap')
    def test_stop_resume_keeps_deadline(self, _):
        with patch.object(Sandbox, '_execute', self.execute):
            self.assertEqual(self.cli('stop', '--run-id', 'trial'), 0)
            self.assertEqual(self.cli('run', *self.args), 2)
            self.assertEqual(len(self.calls), 2)
            deadline = self.paths.run('trial') / 'deadline.json'
            before = deadline.read_bytes()
            self.assertEqual(self.cli('resume', *self.args), 0)
            self.assertEqual(deadline.read_bytes(), before)

    @patch('nightshift.sandbox.shutil.which', return_value='/usr/bin/bwrap')
    def test_failed_worker_never_runs_checks(self, _):
        def fail(sandbox, cmd, timeout):
            done = self.execute(cmd, timeout)
            if '/probe.py' not in cmd:
                done.returncode = 1
            return done
        with patch.object(Sandbox, '_execute', fail):
            self.assertEqual(self.cli('run', *self.args), 2)
            self.assertGreater(len(self.calls), 2)
            self.assertTrue(all(call == ['/usr/bin/true'] for call in self.calls[2:]))
