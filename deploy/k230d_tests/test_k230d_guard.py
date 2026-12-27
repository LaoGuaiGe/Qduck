"""Controller watchdog and recorder, with a virtual clock and no robotd."""
import unittest
from unittest.mock import Mock, patch

from deploy import k230d_guard as recorder, k230d_motion as motion


class GuardTests(unittest.TestCase):
    def test_only_fresh_neutral_can_resume_after_a_gap(self):
        drive = motion.Drive('page')
        drive.started = drive.active = True
        drive.gateway = Mock()
        drive.gateway.request.return_value = {'forwarded': True}
        drive.event = Mock()
        drive.last = drive.last_pong = 0
        move = {'twist': [.1, 0, 0]}
        stop = {'twist': [0, 0, 0]}
        with patch.object(motion.time, 'monotonic', return_value=.20) as clock:
            with self.assertRaises(ValueError):
                drive.request('command', move, 'page', 2)
            self.assertTrue(drive.require_center)
            with self.assertRaises(ValueError):
                drive.request('command', stop, 'page', 1)
            drive.gateway.request.assert_not_called()
            drive.request('command', stop, 'page', 3)
            self.assertFalse(drive.require_center)
            with self.assertRaises(ValueError):
                drive.request('command', move, 'page', 2)
            drive.gateway.request.assert_called_once_with('command', stop, 'page', 3)
            clock.return_value = 5.2
            with self.assertRaises(ValueError):
                drive.request('command', stop, 'page', 4)
            self.assertEqual(drive.parking_since, 5.2)
            self.assertEqual(drive.gateway.request.call_count, 1)

    def test_deadline_and_pose_are_reported_once_without_raw_detail(self):
        snapshot = recorder.Snapshot(1)
        pose = dict(at_us=40, stage='output', read_us=4455, elapsed_us=60807,
                    output_us=None, cpu_us='untrusted', extra='untrusted')
        snapshot.health['k230d_last_pose'] = pose
        off = dict(enabled=False, move={'limited_by': ['k230d:deadline:60']})
        with patch.object(recorder.guard, 'emit') as emit:
            snapshot.update(dict(enabled=True))
            snapshot.update(off)
            pose['at_us'] = 39
            snapshot.update(off)
        events = [call.args[1] for call in emit.call_args_list]
        self.assertEqual(events, ['state', 'pose_tick', 'limit', 'state_off'])
        details = emit.call_args_list[1].kwargs
        self.assertEqual((details['stage'], details['read_us'], details['elapsed_us']),
                         ('output', 4455, 60807))
        self.assertIsNone(details['output_us'])
        self.assertIsNone(details['cpu_us'])
        self.assertNotIn('extra', details)
        emit.assert_any_call(1, 'limit', code='deadline', duration_ms=60)
