"""Re-use the P0 fake transport and fake process, with today's controller."""
import importlib.util
import asyncio
import ast
import threading
import types
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


FIXTURE = Path("/fixture/test_stop_engine.py")
CONTROL = Path.home() / ".local/bin/comfy_maestro_control.py"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(FIXTURE.is_file() and CONTROL.is_file(), "local lifecycle fixtures required")
class SealTests(unittest.TestCase):
    def test_real_adapter_quiesces_then_aborts_without_whole_process_proof(self):
        root = Path.home() / "ai-workspace/apps/visual-ai/ComfyUI"
        with patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()):
            control = load("comfy_maestro_control", CONTROL)
            fake = load("fixture_stop", FIXTURE)
            sys.path.insert(0, str(root))
            from app import shutdown_admission as sa
        tree = ast.parse((root / "execution.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PromptQueue")
        cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in {
            "__init__", "get", "open", "seal", "admission_snapshot", "worker_waiting", "worker_parked"}]
        scope = dict(threading=threading, QueueAdmission=sa.QueueAdmission)
        exec("from __future__ import annotations\n" + ast.unparse(cls), scope)
        q = scope["PromptQueue"](types.SimpleNamespace(queue_updated=lambda: None))
        adapter = sa.ComfyLifecycle(q, "secret-x")
        seen = []

        class Transport:
            def get(self, url, headers):
                view = adapter.state(headers[sa.SECRET_HEADER], headers.get(sa.LEASE_HEADER))
                seen.append(view)
                return view

            def post_with_headers(self, url, headers):
                if not url.endswith("/quiesce"):
                    raise AssertionError(url)
                lease, view = adapter.quiesce(headers[sa.SECRET_HEADER])
                return view, {sa.LEASE_HEADER: lease.token}

            def post(self, url, headers):
                if url.endswith("/lifecycle/seal"):
                    return adapter.seal(headers[sa.SECRET_HEADER], headers[sa.LEASE_HEADER])
                if url.endswith("/lifecycle/abort"):
                    return adapter.abort(headers[sa.SECRET_HEADER], headers[sa.LEASE_HEADER])
                raise AssertionError("unexpected mutation")

        async def exercise():
            asyncio.get_running_loop().set_default_executor(sa.LifecycleExecutor())
            with tempfile.TemporaryDirectory(dir="/tmp/opencode") as tmp:
                fixture = fake.StopTests()
                fixture.state_dir = Path(tmp)
                controller, proc, store, _ = fixture.managed(http=Transport())
                store.data["admission"]["comfy"]["instance"] = adapter.instance
                with self.assertRaisesRegex(control.ControlError, "pre-quiesce state refused"):
                    controller.stop("comfy")
                self.assertEqual(adapter.open_state("secret-x")["epoch"], 0)
                ready = threading.Event()
                wait = q.not_empty.wait
                def waiting(timeout=None):
                    ready.set()
                    return wait(timeout)
                q.not_empty.wait = waiting
                worker = threading.Thread(target=q.get, kwargs=dict(timeout=3, parkable=True), daemon=True)
                worker.start()
                try:
                    self.assertTrue(ready.wait(1))
                    result = controller.stop("comfy")
                    self.assertTrue(result["stopped"])
                    self.assertEqual([s["state"] for s in seen], ["OPEN", "OPEN", "QUIESCING", "SEALED"])
                    self.assertFalse(seen[1]["coverage"]["worker_park"])
                    self.assertTrue(seen[2]["coverage"]["worker_park"])
                    self.assertTrue(seen[2]["sealable"])
                    self.assertFalse(q.admission_snapshot().open)
                    self.assertEqual(len(proc.signals), 1)
                finally:
                    q.open()
                    worker.join(3)
                self.assertFalse(worker.is_alive())
        asyncio.run(exercise())

    def test_unknown_thread_aborts_without_signal(self):
        root = Path.home() / "ai-workspace/apps/visual-ai/ComfyUI"
        with patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()):
            control = load("comfy_maestro_control", CONTROL)
            fake = load("fixture_stop", FIXTURE)
            sys.path.insert(0, str(root))
            from app import shutdown_admission as sa
        tree = ast.parse((root / "execution.py").read_text())
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PromptQueue")
        cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in {
            "__init__", "get", "open", "seal", "admission_snapshot", "worker_waiting", "worker_parked"}]
        scope = dict(threading=threading, QueueAdmission=sa.QueueAdmission)
        exec("from __future__ import annotations\n" + ast.unparse(cls), scope)
        q = scope["PromptQueue"](types.SimpleNamespace(queue_updated=lambda: None))
        adapter = sa.ComfyLifecycle(q, "secret-x")

        class Transport:
            def get(self, url, headers):
                return adapter.state(headers[sa.SECRET_HEADER], headers.get(sa.LEASE_HEADER))
            def post_with_headers(self, url, headers):
                lease, view = adapter.quiesce(headers[sa.SECRET_HEADER])
                return view, {sa.LEASE_HEADER: lease.token}
            def post(self, url, headers):
                if url.endswith("/lifecycle/abort"):
                    return adapter.abort(headers[sa.SECRET_HEADER], headers[sa.LEASE_HEADER])
                raise AssertionError("refused stop mutated state: " + url)

        ready, release, parked = threading.Event(), threading.Event(), threading.Event()
        rogue = threading.Thread(name="rogue-worker", target=lambda: (ready.set(), release.wait(3)))
        rogue.start()
        worker = threading.Thread(target=q.get, kwargs=dict(timeout=3, parkable=True), daemon=True)
        worker.start()
        try:
            self.assertTrue(ready.wait(1))
            # Wait until the prompt consumer is actually waiting for work.
            for _ in range(50):
                if q.worker_waiting():
                    break
                threading.Event().wait(.01)
            self.assertTrue(q.worker_waiting())
            with tempfile.TemporaryDirectory(dir="/tmp/opencode") as tmp:
                fixture = fake.StopTests(); fixture.state_dir = Path(tmp)
                controller, proc, store, _ = fixture.managed(http=Transport())
                store.data["admission"]["comfy"]["instance"] = adapter.instance
                async def attempt():
                    controller.stop("comfy")
                with self.assertRaisesRegex(control.ControlError, "did not reach a sealable idle"):
                    asyncio.run(attempt())
                self.assertTrue(q.admission_snapshot().open)
                self.assertEqual(proc.signals, [])
                state = adapter.open_state("secret-x")
                self.assertEqual(state["epoch"], 1)
                self.assertEqual(state["state"], "OPEN")
                self.assertFalse(state["sealable"])
        finally:
            q.open()
            release.set(); rogue.join(2); worker.join(3)

    def test_activity_after_seal_aborts_before_signal(self):
        with patch.dict(sys.modules), patch.object(sys, "path", sys.path.copy()):
            control = load("comfy_maestro_control", CONTROL)
            fake = load("fixture_stop", FIXTURE)
        self.assertIs(fake.c, control)

        class Wire(fake.EngineHTTP):
            def get(self, url, headers=None):
                view = super().get(url, headers)
                view["coverage"]["lifecycle_auth"] = True
                view.update(epoch=int(self.quiesced), committed=False, whole_process_quiet=True,
                            quiesce_protocol=2, counts=dict(request=0, producer=0, worker=0),
                            queue=dict(open=not self.quiesced, pending=0, running=0, worker_tail=0),
                            process_observations=dict(worker_node_tasks=0, child_processes=0,
                                executor_work=0, asset_threads=0, native_threads=2,
                                other_async_tasks=1, thread_set_stable=True, unexpected_threads=[],
                                unexpected_async_tasks=[]))
                if not self.quiesced:
                    view.update(quiesce_protocol=2, classification="UNKNOWN", whole_process_quiet=False,
                                worker_waiting=True, counts=dict(request=0, producer=0, worker=0),
                                queue=dict(open=True, pending=0, running=0, worker_tail=0))
                    view["coverage"].update(lifecycle_auth=True, worker_park=False)
                if self.sealed and fault:
                    if fault == "epoch":
                        view["epoch"] += 1
                    elif fault == "quiet":
                        view["whole_process_quiet"] = False
                    else:
                        view["process_observations"][fault] = 1
                return view

            def post(self, url, headers=None):
                if url.endswith("/lifecycle/quiesce"):
                    return dict(super().post(url, headers), epoch=1)
                if url.endswith("/lifecycle/seal"):
                    response = self.get(url.rsplit("/", 1)[0] + "/state", headers)
                    super().post(url, headers)
                    return dict(response, state="SEALED")
                return super().post(url, headers)

        for fault in ("executor_work", "asset_threads", "worker_node_tasks", "child_processes",
                      "epoch", "quiet", None):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory(dir="/tmp/opencode") as tmp:
                fixture = fake.StopTests()
                fixture.state_dir = Path(tmp)
                wire = Wire("comfy")
                controller, proc, _, _ = fixture.managed(http=wire)
                if fault:
                    with self.assertRaisesRegex(control.ControlError, "seal verification failed"):
                        controller.stop("comfy")
                    self.assertTrue(wire.aborted)
                    self.assertEqual(proc.signals, [])
                else:
                    self.assertTrue(controller.stop("comfy")["stopped"])
                    self.assertEqual(len(proc.signals), 1)
