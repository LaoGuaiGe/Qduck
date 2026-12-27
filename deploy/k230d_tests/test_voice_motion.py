"""Offline tests for voice-driven movement. No hardware, credentials or audio needed."""
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from deploy.k230d_beak import Beak
from deploy.k230d_events import Agreements


class VoiceMotionTests(unittest.TestCase):
    def test_beak_rejects_clicks_and_closes_after_silence(self):
        beak = Beak()
        for level in (0, 5500, 0, 200, 0):
            self.assertEqual(beak.update(level, 320), 0)
        opened = [beak.update(5500, 320) for _ in range(4)]
        self.assertGreater(max(opened), .4)
        self.assertLessEqual(max(opened), .6)
        for _ in range(3):
            last = beak.update(0, 320)
        self.assertEqual(last, 0)
        self.assertEqual(beak.update(5500, 320), 0)

    def test_agreement_reversal_and_cancellation_are_call_local(self):
        rules = Agreements()
        self.assertEqual(rules.apply('我说苹果你就点头，我说香蕉你就摇头'), 'set')
        self.assertEqual(rules.match_user('苹果'), 'nod')
        self.assertIsNone(rules.match_user('苹果？'))
        self.assertIsNone(Agreements().match_user('苹果'))
        self.assertEqual(rules.apply('反过来'), 'change')
        self.assertEqual(rules.match_user('苹果'), 'shake')
        self.assertEqual(rules.match_user('香蕉'), 'nod')
        self.assertEqual(rules.apply('取消约定'), 'cancel')
        self.assertIsNone(rules.match_user('苹果'))

    def test_speech_cannot_take_over_manual_or_parking_control(self):
        path = Path(__file__).resolve().parents[1] / 'k230d_motion.py'
        with patch.dict(sys.modules, {'web': SimpleNamespace(server=Mock())}):
            module = runpy.run_path(str(path))
        drive = module['Drive']('test')
        drive.started = drive.active = True
        drive.gateway = SimpleNamespace(mode='policy', rpc=Mock())
        rpc = drive.gateway.rpc.call
        sway = [1., 0., -1.]
        with patch.object(module['time'], 'monotonic_ns', return_value=1000000000):
            drive.speech(.4, sway_deg=sway)
            drive.forward_speech()
            rpc.assert_called_once_with('robot.xgo.speech', dict(
                at_ms=1000, mouth=.4, listening=False, sway_deg=sway))
            drive.speech(0, listening=True, sway_deg=sway)
            drive.forward_speech()
            self.assertNotIn('sway_deg', rpc.call_args.args[1])
            rpc.reset_mock()
            drive.speech(.4, sway_deg=sway)
            drive.gateway.mode = 'manual'
            drive.forward_speech()
            self.assertIsNone(drive.head_gesture(1, 'nod'))
            drive.gateway.mode = 'policy'
            drive.parking_since = 1
            drive.forward_speech()
            self.assertIsNone(drive.head_gesture(2, 'shake'))
            rpc.assert_not_called()
