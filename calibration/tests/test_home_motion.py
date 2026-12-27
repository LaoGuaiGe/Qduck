from copy import deepcopy
import importlib.util
from pathlib import Path
import sys
import threading
import unittest


CALIBRATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CALIBRATION))
spec = importlib.util.spec_from_file_location("qduck_calibration_server", CALIBRATION / "server.py")
calibration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(calibration)

HOME_ID = 23
GOAL = 42
TORQUE = 40


class MemoryBus(calibration.Bus):
    """Real mode-4 encoding and arming over in-memory registers."""

    def __init__(self, positions):
        self.positions = {sid: positions.get(sid, 2048) for sid in calibration.IDS}
        self.modes = dict.fromkeys(calibration.IDS, 4)
        self.power = dict.fromkeys(calibration.IDS, False)
        self.registers = {}
        self.turn_offsets = {}
        self.raw_positions = {}
        self.original_speeds = {}
        self.speed_restore_path = None
        self.position_limits = {sid: (0, 4095) for sid in calibration.IDS}
        self.writes = []

    def read_raw(self, sid, address, size):
        if address == 56:
            return self.position_word(self.positions[sid]).to_bytes(2, "little") + bytes(size - 2)
        if address == 33:
            return bytes([self.modes[sid]])
        if address == TORQUE:
            return bytes([self.power[sid]])
        if address == 9:
            return bytes([0, 0, 255, 15])
        return self.registers.get((sid, address), b"\x01\x00" if address in (44, 46) else bytes(size))

    def write_raw(self, sid, address, data):
        data = bytes(data)
        self.writes.append((sid, address, data))
        self.registers[sid, address] = data
        if address == TORQUE:
            self.power[sid] = bool(data[0])
        elif address == GOAL:
            self.positions[sid] = self.signed_position(int.from_bytes(data, "little"))

    def clear_turns(self, sid):
        if self.power[sid]:
            raise AssertionError("turn reset attempted with torque on")
        self.writes.append((sid, "clear_turns", b""))
        self.positions[sid] %= 4096

    def feedback(self, sid, now):
        count = int.from_bytes(self.read(sid, 56, 2), "little")
        raw = self.raw_positions[sid]
        return {sid: {"count": count, "position_raw": raw, "position_signed": self.signed_position(raw),
                      "torque": self.power[sid], "at": now, "error": None}}

    def goals(self, sid):
        return [self.signed_position(int.from_bytes(data, "little"))
                for joint, address, data in self.writes if joint == sid and address == GOAL]


def make_app(positions, targets):
    # Skip the application constructor, which opens the real bus and reads a profile.
    app = calibration.App.__new__(calibration.App)
    app.lock = threading.RLock()
    app.leaving = False
    app.id_setup = type("IdleIdSetup", (), {"active": False})()
    app.revision = 1
    app.saved = {
        "zero": {str(sid): targets.get(sid, 2048) for sid in calibration.IDS},
        "sign": {str(sid): 1 for sid in calibration.IDS},
        "lim": {str(sid): [0, 4095] for sid in calibration.IDS},
        "limits_pending": [],
    }
    app.profile = deepcopy(app.saved)
    app.bus = MemoryBus(positions)
    app.motion = calibration.MotionCoordinator(app.bus)
    return app


def home_one(app, sid=HOME_ID):
    return app.command({"op": "home_one", "id": sid, "revision": app.revision, "speed": 5})


def finish_home(app, sid=HOME_ID):
    start = app.motion.job["last"]
    for step in range(1, 501):
        now = start + step / 10
        app.motion.tick(app.bus.feedback(sid, now), now)
        if app.motion.job is None:
            return
    raise AssertionError("simulated HOME did not finish")


class HomeMotionTests(unittest.TestCase):
    def test_single_home_refuses_long_paths_in_both_directions_and_exactly_half_turn(self):
        cases = ((154, 3644), (3644, 154), (1596, 3644), (3644, 1596))
        for initial, target in cases:
            with self.subTest(initial=initial, target=target):
                app = make_app({HOME_ID: initial}, {HOME_ID: target})
                with self.assertRaises((ValueError, OSError)) as refused:
                    home_one(app)
                self.assertIn(str(HOME_ID), str(refused.exception))
                self.assertEqual(app.bus.writes, [])
                self.assertIsNone(app.motion.job)

    def test_all_home_refuses_long_path_before_any_joint_is_written(self):
        for sid in (HOME_ID, calibration.IDS[-1]):
            with self.subTest(sid=sid):
                app = make_app({sid: 154}, {sid: 3644, calibration.IDS[0]: 2100})
                with self.assertRaises((ValueError, OSError)) as refused:
                    app.command({"op": "home", "revision": app.revision, "speed": 5})
                self.assertIn(str(sid), str(refused.exception))
                self.assertEqual(app.bus.writes, [])
                self.assertIsNone(app.motion.job)

    def test_all_home_rejects_late_unknown_mode_without_touching_earlier_joints(self):
        later = calibration.IDS[-1]
        app = make_app({}, {calibration.IDS[0]: 2100})
        app.bus.modes[later] = 2
        with self.assertRaises((ValueError, OSError)):
            app.command({"op": "home", "revision": app.revision, "speed": 5})
        self.assertEqual([entry for entry in app.bus.writes if entry[0] != later], [])
        self.assertIsNone(app.motion.job)

    def test_live_crossing_releases_torque_even_before_next_goal_is_due(self):
        for initial, target, crossing in ((4050, 3900, 4096), (40, 160, -1)):
            with self.subTest(crossing=crossing):
                app = make_app({HOME_ID: initial}, {HOME_ID: target})
                home_one(app)
                self.assertTrue(app.bus.power[HOME_ID])
                now = app.motion.job["last"]
                app.bus.positions[HOME_ID] = crossing
                start = len(app.bus.writes)
                app.motion.tick(app.bus.feedback(HOME_ID, now), now)
                self.assertIsNone(app.motion.job)
                self.assertFalse(app.bus.power[HOME_ID])
                self.assertTrue(app.motion.status["error"])
                self.assertEqual(app.bus.writes[start:], [(HOME_ID, TORQUE, b"\x00")])

    def test_short_home_and_already_at_home_keep_normal_behavior(self):
        for initial, target in ((1597, 3644), (3644, 3480), (3644, 3644)):
            with self.subTest(initial=initial, target=target):
                app = make_app({HOME_ID: initial}, {HOME_ID: target})
                home_one(app)
                finish_home(app)
                goals = app.bus.goals(HOME_ID)
                self.assertEqual((goals[0], goals[-1]), (initial, target))
                self.assertEqual(goals, sorted(goals, reverse=target < initial))
                self.assertTrue(app.bus.power[HOME_ID])
                self.assertTrue(app.motion.status["reached"])
                self.assertNotIn((HOME_ID, "clear_turns", b""), app.bus.writes)

    def test_released_negative_count_can_clear_volatile_turns_and_use_short_home(self):
        app = make_app({HOME_ID: -6}, {HOME_ID: 3974})
        home_one(app)
        finish_home(app)
        goals = app.bus.goals(HOME_ID)
        self.assertEqual((goals[0], goals[-1]), (4090, 3974))
        self.assertEqual(goals, sorted(goals, reverse=True))
        reset = (HOME_ID, "clear_turns", b"")
        self.assertEqual(app.bus.writes.count(reset), 1)
        first_goal = next(entry for entry in app.bus.writes if entry[1] == GOAL)
        self.assertLess(app.bus.writes.index(reset), app.bus.writes.index(first_goal))
        self.assertTrue(app.bus.power[HOME_ID])


if __name__ == "__main__":
    unittest.main()
