import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from nightshift.config import load_lab_config
from nightshift.import_export import (SourceSelection, StorageError, check_disk_budget,
                                      export_run, import_source, selected_manifest, tree_problems,
                                      verify_source_unchanged)
from nightshift.paths import LabPaths
from nightshift.sandbox import Backend, Sandbox
from nightshift.state import Task, TaskState
from nightshift.supervisor import RunSpec, Supervisor


class T05Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.paths = LabPaths(base / 'lab')
        for name in ('config', 'policy'):
            shutil.copytree(Path(__file__).parents[1] / name, self.paths.root / name)
        self.source = base / 'source'
        self.source.mkdir()
        (self.source / 'a.txt').write_text('original\n')
        (self.source / 'b.bin').write_bytes(b'\x00\xff\x10data')
        import_source(self.paths, 'r1', SourceSelection(source=str(self.source)))

    def test_changed_original_blocks_completion(self):
        ws = self.paths.run_workspace('r1')
        (ws / 'a.txt').write_text('candidate\n')
        (ws / 'b.bin').write_bytes(b'\x00\xff\x10new')
        (self.source / 'a.txt').write_text('changed on host\n')
        result = verify_source_unchanged(self.paths, 'r1')
        self.assertFalse(result['matched'])
        self.assertEqual(result['changed'], ['a.txt'])
        TaskState(self.paths, 'r1').add(Task('T1', 'task', ('R1',), ('true',)))
        config = load_lab_config(self.paths, profile='autonomous', harness='opencode', orchestrator='hats')
        fake_adapter = mock.Mock()
        fake_adapter.command.return_value = ['true']
        fake_verifier = mock.Mock()
        fake_verifier.run.return_value = [mock.Mock(command='true', exit_code=0, output='', trusted=True)]
        backend = Backend('fake', 'true', verified=True)
        with mock.patch.object(Sandbox, 'verify', return_value=backend), \
                mock.patch.object(Sandbox, 'run', return_value=mock.Mock(returncode=0)):
            result = Supervisor(self.paths, RunSpec('r1', 'opencode', 'hats', 'deepseek', 1),
                                config, fake_adapter, fake_verifier).run()
        self.assertEqual(result.status, 'blocked')
        self.assertFalse(result.report['fingerprints']['matched'])

    def test_disk_budget_blocks_and_is_reported(self):
        cfg = self.paths.config / 'lab.toml'
        text = cfg.read_text().replace('run_disk_gib = 10', 'run_disk_gib = 0.000001')
        cfg.write_text(text)
        (self.paths.run_workspace('r1') / 'big.txt').write_bytes(b'x' * 4096)
        with self.assertRaises(StorageError):
            check_disk_budget(self.paths, 'r1')
        with self.assertRaises(StorageError):
            export_run(self.paths, 'r1')
        # Restore config budget then prove export also refuses changed original.
        cfg.write_text(cfg.read_text().replace('run_disk_gib = 0.000001', 'run_disk_gib = 10'))
        original = (self.source / 'a.txt').read_text()
        (self.source / 'a.txt').write_text('modified later')
        with self.assertRaises(Exception):
            export_run(self.paths, 'r1')
        (self.source / 'a.txt').write_text(original)
        cfg.write_text(cfg.read_text().replace('run_disk_gib = 10', 'run_disk_gib = 0.000001'))
        TaskState(self.paths, 'r1').add(Task('T1', 'task', ('R1',), ('true',)))
        config = load_lab_config(self.paths, profile='autonomous', harness='opencode', orchestrator='hats')
        adapter = mock.Mock()
        adapter.command.return_value = ['true']
        backend = Backend('fake', 'true', verified=True)
        with mock.patch.object(Sandbox, 'verify', return_value=backend):
            result = Supervisor(self.paths, RunSpec('r1', 'opencode', 'hats', 'deepseek', 1),
                                config, adapter, mock.Mock()).run()
        self.assertEqual(result.status, 'blocked')
        self.assertIn('disk budget', result.reason)

    def test_links_and_special_files_rejected(self):
        ws = self.paths.run_workspace('r1')
        os.symlink(self.paths.run_workspace('r1') / 'a.txt', ws / 'link')
        self.assertTrue(tree_problems(ws))
        with self.assertRaises(Exception):
            export_run(self.paths, 'r1')
        (ws / 'link').unlink()
        fifo = ws / 'pipe'
        os.mkfifo(fifo)
        self.assertTrue(tree_problems(ws))
        with self.assertRaises(Exception):
            export_run(self.paths, 'r1')

    def test_binary_export_roundtrip(self):
        ws = self.paths.run_workspace('r1')
        (ws / 'b.bin').write_bytes(b'\x00\xff\x10new')
        (ws / 'added.png').write_bytes(b'\x89PNG\r\n\x1a\n\x00\x01')
        summary = export_run(self.paths, 'r1')
        self.assertIn('b.bin', summary['binary'])
        self.assertIn('added.png', summary['binary'])
        self.assertEqual((self.paths.run_export('r1') / 'new-files' / 'b.bin').read_bytes(),
                         b'\x00\xff\x10new')
        self.assertEqual((self.paths.run_export('r1') / 'new-files' / 'added.png').read_bytes(),
                         b'\x89PNG\r\n\x1a\n\x00\x01')
        self.assertIn(summary['changes']['b.bin']['sha256'], (self.paths.run_export('r1') / 'manifest.json').read_text())
        # original untouched
        self.assertEqual((self.source / 'b.bin').read_bytes(), b'\x00\xff\x10data')

    def test_original_links_special_and_secrets_not_selected(self):
        bad = Path(self.tmp.name) / 'bad'
        bad.mkdir()
        (bad / 'ok.txt').write_text('ok')
        os.symlink(bad / 'ok.txt', bad / 'link')
        os.mkfifo(bad / 'fifo')
        _, problems = selected_manifest(bad)
        reasons = {p['reason'] for p in problems}
        self.assertIn('symlink', reasons)
        self.assertIn('special or oversized', reasons)


if __name__ == '__main__':
    unittest.main()
