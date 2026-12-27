"""Authorize one gamepad during a single BlueZ pairing transaction."""
import re
import sys
import time

BLUEZ = 'org.bluez'
ADAPTER = BLUEZ + '.Adapter1'
DEVICE = BLUEZ + '.Device1'
AGENT_MANAGER = BLUEZ + '.AgentManager1'
PROPERTIES = 'org.freedesktop.DBus.Properties'
AGENT_PATH = '/org/easyduck/PairingAgent'
MAC = re.compile(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}')
HID_UUIDS = {'00001124-0000-1000-8000-00805f9b34fb',
             '00001812-0000-1000-8000-00805f9b34fb'}
AGENT_XML = '''<node><interface name="org.bluez.Agent1">
  <method name="Release"/>
  <method name="Cancel"/>
  <method name="RequestAuthorization"><arg type="o" direction="in"/></method>
  <method name="AuthorizeService"><arg type="o" direction="in"/><arg type="s" direction="in"/></method>
  <method name="RequestConfirmation"><arg type="o" direction="in"/><arg type="u" direction="in"/></method>
  <method name="RequestPinCode"><arg type="o" direction="in"/><arg type="s" direction="out"/></method>
  <method name="DisplayPinCode"><arg type="o" direction="in"/><arg type="s" direction="in"/></method>
  <method name="RequestPasskey"><arg type="o" direction="in"/><arg type="u" direction="out"/></method>
  <method name="DisplayPasskey">
    <arg type="o" direction="in"/><arg type="u" direction="in"/><arg type="q" direction="in"/>
  </method>
</interface></node>'''


class PairingError(Exception):
    pass


class PairingAgent:
    def __init__(self, owner, device, deadline):
        self.owner = owner
        self.device = device
        self.deadline = deadline
        self.active = True

    def method_call(self, _bus, sender, _path, _interface, method, parameters, invocation):
        if sender != self.owner:
            invocation.return_dbus_error(BLUEZ + '.Error.Rejected', 'Unauthorized caller')
            return
        if method in ('Release', 'Cancel'):
            if method == 'Release':
                self.active = False
            invocation.return_value(None)
            return
        args = parameters.unpack()
        selected = self.active and time.monotonic() < self.deadline and args[0] == self.device
        allowed = method == 'RequestAuthorization' or (method == 'AuthorizeService' and
                                                        args[1].lower() in HID_UUIDS)
        if selected and allowed:
            invocation.return_value(None)
        else:
            invocation.return_dbus_error(BLUEZ + '.Error.Rejected', 'Outside gamepad authorization')


def wait_for_sample(GLib, context, loop):
    def wake(*_):
        loop.quit()
        return False

    timer = GLib.timeout_source_new(200)
    timer.set_callback(wake)
    timer.attach(context)
    try:
        loop.run()
    finally:
        timer.destroy()


def pair_gamepad(address, adapter_address, Gio, GLib):
    context = GLib.MainContext.new()
    context.push_thread_default()
    bus = None
    stage = 'agent'
    try:
        bus_address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SYSTEM, None)
        flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
        bus = Gio.DBusConnection.new_for_address_sync(bus_address, flags, None, None)
        owner, = bus.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
                               'org.freedesktop.DBus', 'GetNameOwner', GLib.Variant('(s)', (BLUEZ,)),
                               None, Gio.DBusCallFlags.NO_AUTO_START, 2000, None).unpack()
        objects, = bus.call_sync(owner, '/', 'org.freedesktop.DBus.ObjectManager', 'GetManagedObjects',
                                 None, None, Gio.DBusCallFlags.NO_AUTO_START, 2000, None).unpack()
        adapters = {path for path, interfaces in objects.items()
                    if interfaces.get(ADAPTER, {}).get('Address', '').upper() == adapter_address
                    and interfaces[ADAPTER].get('Powered')}
        matches = [path for path, interfaces in objects.items()
                   if interfaces.get(DEVICE, {}).get('Address', '').upper() == address
                   and interfaces[DEVICE].get('Adapter') in adapters
                   and not interfaces[DEVICE].get('Blocked')]
        if len(matches) != 1:
            raise PairingError('agent device_unavailable')
        device, = matches
        deadline = time.monotonic() + 40
        loop = GLib.MainLoop.new(context, False)

        def call(path, interface, method, parameters=None, timeout=2, cleanup=False):
            if not cleanup:
                timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise PairingError(stage + ' timeout')

            def reply(connection, pending, _user_data):
                nonlocal result, failure
                try:
                    result = connection.call_finish(pending)
                except GLib.Error as error:
                    failure = error
                finally:
                    loop.quit()

            result = failure = None
            bus.call(owner, path, interface, method, parameters, None, Gio.DBusCallFlags.NO_AUTO_START,
                     max(1, int(timeout * 1000)), None, reply, None)
            loop.run()
            if failure is not None:
                remote = Gio.DBusError.get_remote_error(failure)
                if (remote == 'org.freedesktop.DBus.Error.NoReply' or
                        failure.matches(Gio.io_error_quark(), Gio.IOErrorEnum.TIMED_OUT)):
                    remote = 'timeout'
                if not remote or not re.fullmatch(r'[A-Za-z0-9_.]+', remote):
                    remote = 'dbus_error'
                raise PairingError(stage + ' ' + remote)
            return result.unpack()

        def properties():
            props, = call(device, PROPERTIES, 'GetAll', GLib.Variant('(s)', (DEVICE,)))
            return props

        def connection_stable():
            # Pair can establish an ACL link briefly even if HID authorization fails.
            until = time.monotonic() + 2
            while properties().get('Connected'):
                if time.monotonic() >= until:
                    return True
                wait_for_sample(GLib, context, loop)
            return False

        agent = PairingAgent(owner, device, deadline)
        # Export the Agent on the connection that initiates pairing.
        interface = Gio.DBusNodeInfo.new_for_xml(AGENT_XML).interfaces[0]
        registration = bus.register_object(AGENT_PATH, interface, agent.method_call, None, None)
        if not registration:
            raise PairingError('agent registration_failed')
        agent_path = GLib.Variant('(o)', (AGENT_PATH,))
        try:
            call('/org/bluez', AGENT_MANAGER, 'RegisterAgent',
                 GLib.Variant('(os)', (AGENT_PATH, 'NoInputNoOutput')))
            # Incoming HID authorization is routed to the default agent by BlueZ.
            call('/org/bluez', AGENT_MANAGER, 'RequestDefaultAgent', agent_path)
            stage = 'pair'
            props = properties()
            if not props.get('Paired'):
                try:
                    call(device, DEVICE, 'Pair', timeout=25)
                except PairingError as error:
                    if str(error) == 'pair timeout':
                        agent.active = False
                        try:
                            call(device, DEVICE, 'CancelPairing', cleanup=True)
                        except PairingError:
                            pass
                    raise
                props = properties()
                if not props.get('Paired'):
                    raise PairingError('pair not_paired')
            stage = 'trust'
            if not props.get('Trusted'):
                call(device, PROPERTIES, 'Set', GLib.Variant('(ssv)', (DEVICE, 'Trusted', GLib.Variant('b', True))))
                props = properties()
                if not props.get('Trusted'):
                    raise PairingError('trust not_trusted')
            stage = 'connect'
            if not connection_stable():
                call(device, DEVICE, 'Connect', timeout=12)
                if not connection_stable():
                    raise PairingError('connect disconnected')
        finally:
            agent.active = False
            try:
                call('/org/bluez', AGENT_MANAGER, 'UnregisterAgent', agent_path, cleanup=True)
            except PairingError:
                pass  # Closing the private bus also unregisters the agent.
            bus.unregister_object(registration)
    except GLib.Error:
        raise PairingError(stage + ' dbus_error') from None
    finally:
        if bus is not None:
            try:
                bus.close_sync(None)
            except GLib.Error:
                pass
        context.pop_thread_default()


def main(args):
    if len(args) != 2 or not all(MAC.fullmatch(arg) for arg in args):
        print('agent invalid_device')
        return 1
    try:
        from gi.repository import Gio, GLib
    except ImportError:
        print('agent dependencies_unavailable')
        return 1
    try:
        pair_gamepad(args[0].upper(), args[1].upper(), Gio, GLib)
    except PairingError as error:
        print(error)
        return 1
    print('paired')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
