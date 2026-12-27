from types import SimpleNamespace
import unittest

from server import ApiError, Gateway


IMU_MESSAGE = '姿态传感器（IMU）未就绪，本次请求未执行'
GENERAL_MESSAGE = '正在等待当前关节、IMU、网页指令和模型就绪'
CLIENT = 'imu-readiness-offline'


class FakeRpc:
    def __init__(self):
        self.calls = []

    def call(self, method, params=None):
        self.calls.append((method, params))
        if method == 'robot.control.status':
            return {'owner': 'web', 'ready': True, 'generation': 1}
        if method in {'robot.xgo.command', 'robot.enable'}:
            return {'accepted': True}
        raise AssertionError(f'Unexpected RPC: {method}')


class ImuReadinessTests(unittest.TestCase):
    def gateway(self, *, age=0.1, imu=True, model='verified.onnx', connection_error=''):
        self.rpc = FakeRpc()
        view = {
            'state_age_s': age,
            'connection_error': connection_error,
            'health': {'imu': {'ready': imu}},
            'models': {'walk': model},
        }
        gateway = Gateway(self.rpc, SimpleNamespace(view=lambda: view), pad_check=lambda: False, timely=True)
        gateway.session = CLIENT
        return gateway

    def assert_refused_without_dispatch(self, gateway, text, *, route='mode', command=None):
        if command is None:
            command = {'mode': 'policy'}
        with self.assertRaises(ApiError) as raised:
            gateway.request(route, command, CLIENT, sequence=1)
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual([method for method, _ in self.rpc.calls], ['robot.control.status'])
        self.assertEqual(str(raised.exception), text)

    def test_fresh_state_with_unready_imu_reports_why_policy_is_refused(self):
        self.assert_refused_without_dispatch(self.gateway(imu=False), IMU_MESSAGE)

    def test_hold_and_skill_share_the_same_imu_check(self):
        for route, command in [('mode', {'mode': 'hold'}), ('skill', {'skill': 'sit_toggle'})]:
            with self.subTest(route=route, command=command):
                self.assert_refused_without_dispatch(self.gateway(imu=False), IMU_MESSAGE,
                                                    route=route, command=command)

    def test_stale_or_missing_state_retains_the_existing_refusal(self):
        for age in (0.35, None, -0.01):
            with self.subTest(age=age):
                self.assert_refused_without_dispatch(self.gateway(age=age, imu=False), GENERAL_MESSAGE)

    def test_connection_error_keeps_existing_precedence(self):
        self.assert_refused_without_dispatch(self.gateway(imu=False, connection_error='offline'), GENERAL_MESSAGE)

    def test_missing_walking_model_retains_existing_refusal(self):
        self.assert_refused_without_dispatch(self.gateway(model=None), GENERAL_MESSAGE)

    def test_replayed_sequence_is_rejected_before_the_imu_check(self):
        gateway = self.gateway(imu=False)
        gateway.command_order = (CLIENT, 1)
        self.assert_refused_without_dispatch(gateway, '已忽略过期指令')

    def test_ready_state_still_routes_policy_in_the_same_order(self):
        gateway = self.gateway()
        result = gateway.request('mode', {'mode': 'policy'}, CLIENT, sequence=1)
        self.assertTrue(result['result']['accepted'])
        self.assertEqual([method for method, _ in self.rpc.calls],
                         ['robot.control.status', 'robot.xgo.command', 'robot.enable'])


if __name__ == '__main__':
    unittest.main()
