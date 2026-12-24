import tempfile, time
from pathlib import Path
from unittest import TestCase, mock
from nightshift import phase_runner as r


class FakeSwitcher:
    """In-memory switcher protocol used by drive()."""
    managed_residency = True

    def __init__(self):
        self.active = 'chat'
        self.busy = 0
        self.calls = []

    def current(self):
        return self.active

    def transition(self, target, allowed, owner):
        if self.active == target:
            return
        if self.busy:
            raise r.Hold('Admission busy, paused or unknown')
        if self.active and self.active not in allowed:
            raise r.Hold('Unrelated resident')
        if not self.managed_residency:
            raise r.Hold('Owner-only resident: automatic handoff unavailable')
        self.calls.append((target, self.active, owner))
        self.active = target


class Handoff(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'job.json'
        self.switch = FakeSwitcher()

    def drive(self):
        def work(key):
            return 'ok', False
        return r.drive(self.path,
                       {k: (v, lambda k=k: work(k)) for k, v in
                        [('plate', 'image'), ('check', 'review'), ('motion', 'video'), ('qc', 'review')]},
                       self.switch, 'critic', deadline=time.time() + 300)

    def test_resume(self):
        self.switch.busy = 1
        with self.assertRaises(r.Hold):
            self.drive()
        self.assertEqual(self.switch.calls, [])
        self.switch.busy = 0
        self.drive()
        self.drive()  # idempotent: completed job makes no further switches
        self.assertEqual([c[0] for c in self.switch.calls],
                         [None, 'critic', None, 'critic', 'chat'])
        self.assertEqual(self.switch.active, 'chat')

    def test_protected(self):
        self.switch.managed_residency = False
        with self.assertRaises(r.Hold):
            self.drive()
        self.assertEqual(self.switch.active, 'chat')
        self.assertEqual(self.switch.calls, [])


class FakeGw:
    class WindowError(RuntimeError):
        pass

    def __init__(self):
        self.ids = ['chat']
        self.swapped = []

    def gate_status(self):
        return {"paused": False, "active_slots": 0, "queue": 0, "reason": None}

    def require_idle(self):
        return {"ok": True}

    def resident_rows(self):
        return [dict(id=i, health=True, state='active') for i in self.ids]

    def swap(self, target, reason, **kw):
        self.swapped.append((target, reason, kw))
        self.ids = [] if target is None else [target]
        return {"ok": True, "changed": True, "before": [], "after": self.ids}

    def control_call(self, *a, **k):
        return 200, {"ok": True}


class SwitcherDelegation(TestCase):
    """The real Switcher must delegate to gpu_window.swap, never call
    local-model admission pause / stop / start itself."""

    def test_transition_uses_gpu_window_swap(self):
        fake = FakeGw()
        sw = r.Switcher(mock.Mock())
        with mock.patch.object(r.Switcher, '_gw', return_value=fake):
            sw.transition(None, {'chat'}, 'token-1')
            self.assertEqual(fake.ids, [])
            self.assertEqual(fake.swapped[0][0], None)
            self.assertEqual(fake.swapped[0][1], 'token-1')
            self.assertIn('release_comfy', fake.swapped[0][2])
            sw.transition('critic', {'chat', 'critic'}, 'token-1')
            self.assertEqual(fake.ids, ['critic'])
            self.assertEqual(sw.current(), 'critic')
            sw.transition('critic', {'chat', 'critic'}, 'token-1')
            self.assertEqual(len(fake.swapped), 2)

    def test_transition_refuses_unrelated_and_unmanaged(self):
        fake = FakeGw()
        sw = r.Switcher(mock.Mock())
        with mock.patch.object(r.Switcher, '_gw', return_value=fake):
            with self.assertRaises(r.Hold):
                sw.transition('other', {'critic'}, 'token-1')
            self.assertEqual(fake.swapped, [])
            sw.managed_residency = False
            with self.assertRaises(r.Hold):
                sw.transition(None, {'chat'}, 'token-1')
            self.assertEqual(fake.ids, ['chat'])
