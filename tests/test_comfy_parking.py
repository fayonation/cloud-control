"""Exercise the installed queue in isolation, without importing GPU engines."""
import ast
import asyncio
from pathlib import Path
import threading
import types
import unittest


ROOT = Path.home() / "ai-workspace/apps/visual-ai/ComfyUI"


@unittest.skipUnless((ROOT / "execution.py").is_file(), "local queue adapter not installed")
class Parking(unittest.TestCase):
    def test_cancelled_request_does_not_release_executor(self):
        import sys
        sys.path.insert(0, str(ROOT))
        try:
            from app.shutdown_admission import LifecycleExecutor, process_observations
        finally:
            sys.path.pop(0)

        async def exercise():
            loop = asyncio.get_running_loop()
            self.assertEqual(process_observations()["executor_work"], 0)
            pool = LifecycleExecutor(max_workers=1)
            loop.set_default_executor(pool)
            entered = asyncio.Event()
            release = threading.Event()

            def scan():
                loop.call_soon_threadsafe(entered.set)
                release.wait(3)

            request = asyncio.create_task(asyncio.to_thread(scan))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                queued = pool.submit(lambda: None)
                self.assertEqual(process_observations()["executor_work"], 2)
                self.assertTrue(queued.cancel())
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request
                self.assertEqual(process_observations()["executor_work"], 1)
            finally:
                release.set()
                await loop.shutdown_default_executor()
            self.assertEqual(pool.outstanding(), 0)
        asyncio.run(exercise())

    def test_worker_loop_cancellation_cleanup(self):
        import sys
        sys.path.insert(0, str(ROOT))
        try:
            from app.shutdown_admission import create_node_task, outstanding_nodes
        finally:
            sys.path.pop(0)
        cleaning = threading.Event()
        release = threading.Event()

        async def worker():
            async def node():
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaning.set()
                    await asyncio.to_thread(release.wait, 2)
            task = create_node_task(node())
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        thread = threading.Thread(target=lambda: asyncio.run(worker()))
        thread.start()
        try:
            self.assertTrue(cleaning.wait(1))
            self.assertEqual(outstanding_nodes(), 1)
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(outstanding_nodes(), 0)

    def test_detached_handler_work_outlives_request(self):
        import sys
        sys.path.insert(0, str(ROOT))
        try:
            from app.shutdown_admission import ComfyLifecycle, http_admission_guard, process_observations
        finally:
            sys.path.pop(0)

        async def exercise():
            end = asyncio.Event()
            started = asyncio.Event()
            async def background():
                started.set()
                await end.wait()
            async def handler(request):
                task = asyncio.create_task(background())
                await started.wait()
                return task
            lifecycle = ComfyLifecycle(None, "fixture")
            baseline = process_observations()["other_async_tasks"]
            task = await http_admission_guard(lifecycle, types.SimpleNamespace(path="/custom"), handler)
            try:
                counters = process_observations()
                self.assertEqual(counters["other_async_tasks"], baseline + 1)
                self.assertTrue(any("background" in item for item in counters["unexpected_async_tasks"]))
            finally:
                end.set()
                await task
            self.assertEqual(process_observations()["other_async_tasks"], baseline)
        asyncio.run(exercise())
        self.assertEqual(process_observations()["other_async_tasks"], 0)

    def test_quiesce_during_idle_and_gc(self):
        source = ast.parse((ROOT / "execution.py").read_text())
        queue = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "PromptQueue")
        queue.body = [n for n in queue.body if isinstance(n, ast.FunctionDef) and n.name in {
            "__init__", "get", "open", "seal", "admission_snapshot", "worker_waiting", "worker_parked", "set_flag"}]
        import sys
        sys.path.insert(0, str(ROOT))
        try:
            from app.shutdown_admission import ComfyLifecycle, QueueAdmission, QueueSealed, http_admission_guard
        finally:
            sys.path.pop(0)
        scope = dict(threading=threading, QueueAdmission=QueueAdmission)
        exec("from __future__ import annotations\n" + ast.unparse(queue), scope)
        for parkable in (True, False):
            q = scope["PromptQueue"](types.SimpleNamespace(queue_updated=lambda: None))
            lifecycle = ComfyLifecycle(q, "fixture")
            waiting = threading.Event()
            wait = q.not_empty.wait

            def signal_wait(timeout=None):
                waiting.set()
                return wait(timeout)

            q.not_empty.wait = signal_wait
            thread = threading.Thread(target=q.get, kwargs=dict(timeout=.15, parkable=parkable), daemon=True)
            thread.start()
            self.assertTrue(waiting.wait(1))
            before = lifecycle.open_state("fixture")
            self.assertIs(before["worker_waiting"], parkable)
            self.assertFalse(before["coverage"]["worker_park"])
            lease, state = lifecycle.quiesce("fixture")
            try:
                self.assertEqual(state["coverage"]["worker_park"], parkable)
                self.assertIs(state["whole_process_quiet"], parkable)
                self.assertEqual(state["classification"], "IDLE" if parkable else "UNKNOWN")
                async def control(request):
                    return "control"
                lifecycle.control_handlers = (control,)
                req = types.SimpleNamespace(path="/lifecycle/abort", match_info=types.SimpleNamespace(handler=None))
                self.assertEqual(asyncio.run(http_admission_guard(lifecycle, req, control)).status, 503)
                req.match_info.handler = control
                self.assertEqual(asyncio.run(http_admission_guard(lifecycle, req, control)), "control")
                with self.assertRaises(QueueSealed):
                    q.set_flag("free_memory", True)
                thread.join(.3)
                self.assertIs(thread.is_alive(), parkable)
            finally:
                lifecycle.abort("fixture", lease.token)
                thread.join(1)
            self.assertFalse(thread.is_alive())
