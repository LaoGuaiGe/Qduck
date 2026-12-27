from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'setup'))
import bluez_pair as pair


OWNER = ':1.32'
ADAPTER = '/org/bluez/hci0'
SELECTED = ADAPTER + '/dev_AA_BB_CC_DD_EE_FF'
OTHER = ADAPTER + '/dev_11_22_33_44_55_66'
ADAPTER_MAC = '12:34:56:78:9A:BC'
SELECTED_MAC = 'AA:BB:CC:DD:EE:FF'
REJECTED = 'org.bluez.Error.Rejected'
CLASSIC_HID = '00001124-0000-1000-8000-00805f9b34fb'
LE_HID = '00001812-0000-1000-8000-00805f9b34fb'


def variant(signature, value):
    return SimpleNamespace(unpack=lambda: value)


def ask(callback, method, values=(), sender=OWNER):
    invocation = Mock()
    callback(None, sender, pair.AGENT_PATH, 'org.bluez.Agent1', method,
             variant(None, values), invocation)
    return invocation


class AgentTests(unittest.TestCase):
    def test_selected_device_is_authorized_only_for_input_services(self):
        agent = pair.PairingAgent(OWNER, SELECTED, 20)
        with patch.object(pair.time, 'monotonic', return_value=10):
            requests = [('RequestAuthorization', (SELECTED,))]
            requests.extend(('AuthorizeService', (SELECTED, uuid.upper())) for uuid in (CLASSIC_HID, LE_HID))
            for method, values in requests:
                with self.subTest(method=method, values=values):
                    invocation = ask(agent.method_call, method, values)
                    invocation.return_value.assert_called_once_with(None)
                    invocation.return_dbus_error.assert_not_called()

    def test_wrong_caller_device_profile_and_passkey_requests_are_rejected(self):
        agent = pair.PairingAgent(OWNER, SELECTED, 20)
        requests = [
            ('RequestAuthorization', (SELECTED,), ':1.27'),
            ('RequestAuthorization', (OTHER,), OWNER),
            ('AuthorizeService', (OTHER, CLASSIC_HID), OWNER),
            ('AuthorizeService', (SELECTED, '0000110b-0000-1000-8000-00805f9b34fb'), OWNER),
            ('RequestConfirmation', (SELECTED, 123456), OWNER),
            ('RequestPinCode', (SELECTED,), OWNER),
            ('RequestPasskey', (SELECTED,), OWNER),
            ('DisplayPinCode', (SELECTED, '0000'), OWNER),
            ('DisplayPasskey', (SELECTED, 123456, 0), OWNER),
        ]
        with patch.object(pair.time, 'monotonic', return_value=10):
            for method, values, sender in requests:
                with self.subTest(method=method, values=values, sender=sender):
                    invocation = ask(agent.method_call, method, values, sender)
                    invocation.return_value.assert_not_called()
                    self.assertEqual(invocation.return_dbus_error.call_args.args[0], REJECTED)

    def test_only_bluez_can_release_agent_and_the_deadline_is_enforced(self):
        agent = pair.PairingAgent(OWNER, SELECTED, 20)
        with patch.object(pair.time, 'monotonic', return_value=10):
            forged_release = ask(agent.method_call, 'Release', sender=':1.27')
            self.assertEqual(forged_release.return_dbus_error.call_args.args[0], REJECTED)
            ask(agent.method_call, 'RequestAuthorization', (SELECTED,)).return_value.assert_called_once()
        with patch.object(pair.time, 'monotonic', return_value=20):
            expired = ask(agent.method_call, 'RequestAuthorization', (SELECTED,))
            self.assertEqual(expired.return_dbus_error.call_args.args[0], REJECTED)
        ask(agent.method_call, 'Release').return_value.assert_called_once()
        self.assertFalse(agent.active)


class FakeBusError(Exception):
    def matches(self, *_):
        return False


class PairingBusFixture:
    """Emulate D-Bus method replies and record the lifecycle of one connection."""
    def __init__(self, *, device=None, pair_failure=None, pair_confirms=True,
                 pair_connects=False, disconnect_at=()):
        self.events = []
        self.device = {'Paired': False, 'Trusted': False, 'Connected': False}
        self.device.update(device or {})
        self.pair_failure = pair_failure
        self.pair_confirms = pair_confirms
        self.pair_connects = pair_connects
        self.disconnect_at = list(disconnect_at)
        self.context = Mock()
        self.callback = None
        self.now = 100.0
        self.gio = SimpleNamespace(
            dbus_address_get_for_bus_sync=lambda *_: 'test-bus',
            BusType=SimpleNamespace(SYSTEM=0),
            DBusConnectionFlags=SimpleNamespace(AUTHENTICATION_CLIENT=1, MESSAGE_BUS_CONNECTION=2),
            DBusConnection=SimpleNamespace(new_for_address_sync=lambda *_: self),
            DBusCallFlags=SimpleNamespace(NO_AUTO_START=1),
            DBusError=SimpleNamespace(get_remote_error=str),
            DBusNodeInfo=SimpleNamespace(new_for_xml=lambda _: SimpleNamespace(interfaces=[object()])),
        )
        self.glib = SimpleNamespace(
            MainContext=SimpleNamespace(new=lambda: self.context),
            MainLoop=SimpleNamespace(new=lambda *_: Mock()),
            Error=FakeBusError,
            Variant=variant,
            timeout_source_new=self.timeout_source,
        )

    def timeout_source(self, milliseconds):
        def attach(_context):
            self.now += milliseconds / 1000
            return 1

        return SimpleNamespace(set_callback=Mock(), attach=attach, destroy=Mock())

    def call_sync(self, destination, path, interface, method, *_):
        if method == 'GetNameOwner':
            return variant(None, (OWNER,))
        if (destination, path, method) != (OWNER, '/', 'GetManagedObjects'):
            raise AssertionError((destination, path, interface, method))
        return variant(None, ({
            ADAPTER: {pair.ADAPTER: {'Address': ADAPTER_MAC, 'Powered': True}},
            '/org/bluez/hci1': {pair.ADAPTER: {'Address': '21:34:56:78:9A:BC', 'Powered': True}},
            '/org/bluez/hci1/dev_AA_BB_CC_DD_EE_FF': {
                pair.DEVICE: {'Address': SELECTED_MAC, 'Adapter': '/org/bluez/hci1'},
            },
            SELECTED: {pair.DEVICE: {'Address': SELECTED_MAC, 'Adapter': ADAPTER}},
            OTHER: {pair.DEVICE: {'Address': '11:22:33:44:55:66', 'Adapter': ADAPTER}},
        },))

    def register_object(self, path, _interface, callback, *_):
        self.events.append(('export', path))
        self.callback = callback
        return 1

    def call(self, destination, path, _interface, method, parameters, *_):
        if destination != OWNER:
            raise AssertionError(destination)
        callback, user_data = _[-2:]
        self.events.append((method, path))
        result = variant(None, ())
        if method == 'GetAll':
            if self.disconnect_at and self.now >= self.disconnect_at[0]:
                self.device['Connected'] = False
                self.disconnect_at.pop(0)
            result = variant(None, (dict(self.device),))
        elif method == 'Pair':
            ask(self.callback, 'RequestAuthorization', (SELECTED,)).return_value.assert_called_once()
            if self.pair_failure:
                result = self.pair_failure
            else:
                self.device['Paired'] = self.pair_confirms
                self.device['Connected'] = self.pair_connects
        elif method == 'Set':
            assert parameters.unpack()[:2] == (pair.DEVICE, 'Trusted')
            self.device['Trusted'] = True
        elif method == 'Connect':
            self.device['Connected'] = True
        elif method == 'UnregisterAgent':
            closed = ask(self.callback, 'RequestAuthorization', (SELECTED,))
            assert closed.return_dbus_error.call_args.args[0] == REJECTED
        callback(self, result, user_data)

    def call_finish(self, result):
        if isinstance(result, FakeBusError):
            raise result
        return result

    def unregister_object(self, registration):
        self.events.append(('unexport', registration))

    def close_sync(self, _):
        self.events.append(('close', None))

    def pair(self):
        with patch.object(pair.time, 'monotonic', side_effect=lambda: self.now):
            return pair.pair_gamepad(SELECTED_MAC, ADAPTER_MAC, self.gio, self.glib)


class PairingTransactionTests(unittest.TestCase):
    def assert_cleanup(self, bus):
        self.assertEqual(bus.events[-3:],
                         [('UnregisterAgent', '/org/bluez'), ('unexport', 1), ('close', None)])
        bus.context.pop_thread_default.assert_called_once()

    def test_pair_trust_and_connect_use_selected_device_and_one_agent(self):
        bus = PairingBusFixture()
        bus.pair()
        self.assertEqual([name for name, _ in bus.events if name != 'GetAll'], [
            'export', 'RegisterAgent', 'RequestDefaultAgent', 'Pair', 'Set', 'Connect',
            'UnregisterAgent', 'unexport', 'close',
        ])
        targeted = [path for name, path in bus.events if name in ('GetAll', 'Pair', 'Set', 'Connect')]
        self.assertTrue(targeted)
        self.assertEqual(set(targeted), {SELECTED})
        self.assert_cleanup(bus)

    def test_timeout_cancels_pairing_and_always_removes_agent(self):
        bus = PairingBusFixture(pair_failure=FakeBusError('org.freedesktop.DBus.Error.NoReply'))
        with self.assertRaisesRegex(pair.PairingError, '^pair timeout$'):
            bus.pair()
        self.assertIn(('CancelPairing', SELECTED), bus.events)
        self.assertNotIn(('Set', SELECTED), bus.events)
        self.assertNotIn(('Connect', SELECTED), bus.events)
        self.assert_cleanup(bus)

    def test_pair_reply_without_paired_state_does_not_change_trust(self):
        bus = PairingBusFixture(pair_confirms=False)
        with self.assertRaisesRegex(pair.PairingError, '^pair not_paired$'):
            bus.pair()
        self.assertFalse(bus.device['Trusted'])
        self.assertNotIn(('Connect', SELECTED), bus.events)
        self.assert_cleanup(bus)

    def test_active_paired_trusted_device_skips_extra_operations(self):
        bus = PairingBusFixture(device={'Paired': True, 'Trusted': True, 'Connected': True})
        bus.pair()
        self.assertFalse({'Pair', 'Set', 'Connect'} & {name for name, _ in bus.events})
        self.assertGreaterEqual(bus.now, 102.0)
        self.assert_cleanup(bus)

    def test_transient_pair_link_gets_one_connect_and_a_fresh_stability_window(self):
        bus = PairingBusFixture(pair_connects=True, disconnect_at=(100.4,))
        bus.pair()
        self.assertEqual(bus.events.count(('Connect', SELECTED)), 1)
        self.assertGreaterEqual(bus.now, 102.4)
        self.assert_cleanup(bus)

    def test_link_that_drops_again_after_connect_is_reported_as_unstable(self):
        bus = PairingBusFixture(pair_connects=True, disconnect_at=(100.4, 100.8))
        with self.assertRaisesRegex(pair.PairingError, '^connect disconnected$'):
            bus.pair()
        self.assertEqual(bus.events.count(('Connect', SELECTED)), 1)
        self.assertTrue(bus.device['Paired'])
        self.assertTrue(bus.device['Trusted'])
        self.assertFalse(bus.device['Connected'])
        self.assert_cleanup(bus)
