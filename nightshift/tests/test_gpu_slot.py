import unittest
from unittest import mock

from nightshift import admission


class GpuSlotTests(unittest.TestCase):
    def test_slot_is_released_and_reacquired_with_fresh_request_id(self):
        calls = []

        def client(args, timeout=30):
            calls.append(list(args))
            if args[0] == 'admit':
                return {'decision': 'admitted', 'lease_id': 'ls-new'}
            if args[0] == 'release':
                return {'released': True, 'state': 'released'}
            raise AssertionError(args)

        lease = admission.Lease('ls-old', 'ns-run-task', 'qwen4-x', 'admitted',
                                4096, 600, 'fast')
        with mock.patch.object(admission, '_client', side_effect=client):
            with admission.gpu_slot(lease):
                self.assertEqual(lease.lease_id, '')
                self.assertEqual(calls[0][:2], ['release', '--lease-id'])
                self.assertIn('ls-old', calls[0])
            self.assertEqual(lease.lease_id, 'ls-new')
            self.assertEqual(lease.resumed, 1)
            admit = calls[-1]
            self.assertEqual(admit[0], 'admit')
            rid = admit[admit.index('--request-id') + 1]
            self.assertEqual(rid, 'ns-run-task:r1')

    def test_failure_still_reacquires_and_keeps_original_error(self):
        def client(args, timeout=30):
            if args[0] == 'admit':
                return {'decision': 'admitted', 'lease_id': 'ls-new'}
            return {'released': True, 'state': 'released'}

        lease = admission.Lease('ls-old', 'ns-run-task', 'qwen4-x', 'admitted')
        with mock.patch.object(admission, '_client', side_effect=client):
            with self.assertRaises(ValueError):
                with admission.gpu_slot(lease):
                    raise ValueError('render failed')
        self.assertEqual(lease.lease_id, 'ls-new')

    def test_no_lease_is_a_noop(self):
        with mock.patch.object(admission, '_client') as client:
            with admission.gpu_slot(None):
                pass
            client.assert_not_called()

    def test_resume_failure_without_active_error_raises_admission_error(self):
        def client(args, timeout=30):
            if args[0] == 'admit':
                return {'decision': 'failed', 'reason': 'capacity'}
            return {'released': True, 'state': 'released'}

        lease = admission.Lease('ls-old', 'ns-run-task', 'qwen4-x', 'admitted')
        with mock.patch.object(admission, '_client', side_effect=client):
            with self.assertRaises(admission.AdmissionError):
                with admission.gpu_slot(lease):
                    pass


if __name__ == '__main__':
    unittest.main()
