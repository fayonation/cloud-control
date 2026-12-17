import json
import shutil
import tempfile
from nightshift.import_export import manifest
import unittest
from pathlib import Path
from unittest import mock

from nightshift.config import load_lab_config
from nightshift.paths import LabPaths
from nightshift.sandbox import Backend, Sandbox, SandboxUnavailable
from nightshift.state import Task, TaskState
from nightshift.supervisor import RunSpec, Supervisor


class FakeAdapter:
    def __init__(self, status: str = "done") -> None:
        self.status = status
        self.calls: list[str] = []

    def command(self, task, workspace, env):
        self.calls.append(task.id)
        return ['fixture']


class FakeVerifier:
    def __init__(self, code: int = 0) -> None:
        self.code = code

    def run(self, backend, workspace, commands, env):
        return [mock.Mock(command=c, exit_code=self.code, output="", trusted=True) for c in commands]


class SupervisorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.paths = LabPaths(self.tmp.name)
        self.paths.ensure()
        ws = self.paths.run_workspace('r1')
        ws.mkdir(parents=True)
        source = self.paths.root / 'source'
        source.mkdir()
        (self.paths.run('r1') / 'import.json').write_text(json.dumps(
            {'source': str(source), 'exclude': [], 'baseline': manifest(ws)}))
        worker = mock.patch.object(Sandbox, 'run', return_value=mock.Mock(returncode=0))
        self.worker = worker.start()
        self.addCleanup(worker.stop)
        shutil.copytree(Path(__file__).parents[1] / "config", self.paths.config)
        shutil.copytree(Path(__file__).parents[1] / "policy", self.paths.policy)
        self.config = load_lab_config(self.paths, profile="autonomous", harness="opencode", orchestrator="hats")
        self.spec = RunSpec("r1", "opencode", "hats", "deepseek", hours=1)
        self.state = TaskState(self.paths, "r1")
        self.state.add(Task("T1", "first", ("R1",), ("true",)))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fails_closed_without_backend(self) -> None:
        supervisor = Supervisor(self.paths, self.spec, self.config, FakeAdapter(), FakeVerifier())
        with mock.patch.object(Sandbox, "verify", side_effect=SandboxUnavailable("none")):
            result = supervisor.run()
        self.worker.assert_not_called()
        self.assertEqual(result.status, "blocked")
        self.assertIn("none", result.reason)

    def test_passes_with_verified_backend(self) -> None:
        adapter = FakeAdapter()
        supervisor = Supervisor(self.paths, self.spec, self.config, adapter, FakeVerifier())
        backend = Backend("fake", "true", verified=True)
        with mock.patch.object(Sandbox, "verify", return_value=backend):
            result = supervisor.run()
        self.assertEqual(result.status, "complete")
        self.assertEqual(adapter.calls, ["T1"])
        self.assertEqual(self.state.load()[0].status, "passed")

    def test_failed_check_marks_failed(self) -> None:
        supervisor = Supervisor(self.paths, self.spec, self.config, FakeAdapter(), FakeVerifier(code=1))
        backend = Backend("fake", "true", verified=True)
        with mock.patch.object(Sandbox, "verify", return_value=backend):
            supervisor.run()
        self.assertEqual(self.state.load()[0].status, "failed")

    def test_no_adapter_is_blocked(self) -> None:
        supervisor = Supervisor(self.paths, self.spec, self.config)
        self.assertEqual(supervisor.run().status, "blocked")


if __name__ == "__main__":
    unittest.main()
