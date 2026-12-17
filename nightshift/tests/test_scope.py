from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from nightshift.scope import limits, main, scoped_command, verify_limits


class ScopeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.unit = 'nightshift-a.scope'
        self.group = self.root / 'slice' / self.unit
        self.group.mkdir(parents=True)
        self.membership = '0::/slice/' + self.unit
        self.spec = (8 * 2**30, 4, 256)
        for key, value in {'memory.max': str(self.spec[0]), 'memory.swap.max': '0',
                           'cpu.max': '400000 100000', 'pids.max': '256'}.items():
            (self.group / key).write_text(value)

    def test_limits(self):
        verify_limits(self.membership, self.root, self.unit, *self.spec)
        for membership in ('', '0::/slice/other.scope', '0::/../' + self.unit,
                           '1:memory:/slice/' + self.unit, self.membership + '\n0::/other'):
            with self.assertRaises(ValueError):
                verify_limits(membership, self.root, self.unit, *self.spec)
        for key, bad in [('memory.max', 'max'), ('memory.max', str(self.spec[0]+1)),
                         ('cpu.max', 'max 100000'), ('cpu.max', '400001 100000'),
                         ('cpu.max', '0 1000'), ('pids.max', '257'), ('memory.swap.max', '1')]:
            file = self.group / key
            good = file.read_text()
            file.write_text(bad)
            with self.assertRaises(ValueError):
                verify_limits(self.membership, self.root, self.unit, *self.spec)
            file.write_text(good)

    def test_reject_unsafe_settings(self):
        valid = {'budgets.worker_memory_gib': 8, 'budgets.worker_cpus': 4, 'budgets.worker_tasks': 256}
        self.assertEqual(limits(valid), self.spec)
        for key, value in valid.items():
            for bad in (None, True, 0, -1, value+1):
                with self.assertRaises(ValueError):
                    limits({**valid, key: bad})

    def test_scope_and_exec_contract(self):
        inner = ['/usr/bin/bwrap', '--clearenv', '--', 'echo', '$HOME']
        cmd = scoped_command(inner, self.spec)
        self.assertEqual(cmd[-len(inner):], inner)
        self.assertEqual(cmd[:3], ['/usr/bin/systemd-run', '--user', '--scope'])
        for arg in ('--expand-environment=no', 'MemoryMax=8589934592', 'MemorySwapMax=0',
                    'CPUQuota=400%', 'TasksMax=256'):
            self.assertIn(arg, cmd)
        with patch('nightshift.scope.os.execve') as execute, \
                patch('nightshift.scope.verify_limits', side_effect=ValueError('bad scope')):
            with self.assertRaises(ValueError):
                main(self.unit, *self.spec, *inner)
            with self.assertRaises(ValueError):
                main(self.unit, *self.spec, '/bin/true')
            execute.assert_not_called()
