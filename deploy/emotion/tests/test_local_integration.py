import unittest

from deploy.emotion import plan
from deploy.k230d_live import DEFAULT_SETTINGS, HeadGuard, HeadTools, SessionSettings


class FakeWS:
    def __init__(self):
        self.events = []

    def event(self, name, **data):
        self.events.append((name, data))


class FakePlanner:
    def __init__(self):
        self.calls = []

    def plan(self, text, prior, commit=True):
        self.calls.append((text, prior, commit))
        p = plan.from_tool_args({
            'emotion': 'curious', 'intensity': 0.8, 'cause': '神秘礼物',
            'gesture': 'tilt', 'direction': 'right',
            'speech_intent': '好奇地追问', 'speech_style': 'excited',
        })
        return {'plan': p.as_dict(), 'instruction': '本轮计划：好奇，歪头，追问。',
                'hint': '本轮情绪：好奇；身体会歪头。直接自然回应。', 'source': 'semantic'}


class LocalPlanIntegrationTests(unittest.TestCase):
    def test_plan_is_requested_before_response_and_action_is_submitted(self):
        ws, calls = FakeWS(), []
        planner = FakePlanner()
        h = HeadTools(ws, lambda now, pose: calls.append(pose) or None, planner=planner)
        h.receive('input.transcript.done', {'turn': 't1', 'text': '我给你准备了一个神秘礼物。'})
        self.assertEqual([c[2] for c in planner.calls], [False], 'preview must land before the reply')
        self.assertIn('歪头', h.guard.plan_prompt)
        h.receive('input.completed', {'outcome': 'response', 'run_id': 'r1', 'turn': 't1'})
        self.assertEqual(planner.calls[0][0], '我给你准备了一个神秘礼物。')
        self.assertEqual([c[2] for c in planner.calls], [False, True], 'only the final call commits state')
        self.assertIn('歪头', h.guard.plan_prompt)
        self.assertEqual(calls, [])
        h.receive('response.created', {'run_id': 'r1', 'turn_id': 't1'})
        h.audio_start('r1')
        self.assertEqual(calls, [])
        h.acoustic(('r1', 't1'), (0, 0, 0), None)
        h.acoustic(('r1', 't1'), (0, 0, 0), None)
        self.assertEqual(calls, ['tilt_right'])
        self.assertIn('未执行', h.guard.body)
        self.assertEqual(h.guard.receipt[1:], ('tilt_right', 'skipped'))
        self.assertEqual(ws.events, [], 'skipping a gesture must not force a session update')

    def test_split_transcript_segments_are_planned_once(self):
        ws, calls = FakeWS(), []
        planner = FakePlanner()
        h = HeadTools(ws, lambda now, pose: calls.append(pose) or None, planner=planner)
        h.receive('input.transcript.done', {'turn': 't1', 'text': '我给你准备了一个'})
        h.receive('input.transcript.done', {'turn': 't2', 'text': '神秘礼物。'})
        self.assertEqual([c[2] for c in planner.calls], [False, False])
        h.receive('input.completed', {'outcome': 'response', 'run_id': 'r1', 'turn': 't2'})
        self.assertEqual([c[2] for c in planner.calls], [False, False, True])
        self.assertEqual(sum(1 for c in planner.calls if c[2]), 1)
        self.assertIn('神秘礼物', next(c[0] for c in planner.calls if c[2]))
        self.assertEqual(calls, [])
        h.receive('response.created', {'run_id': 'r1', 'turn_id': 't2'})
        h.audio_start('r1')
        self.assertEqual(calls, [])
        h.acoustic(('r1', 't2'), (0, 0, 0), None)
        h.acoustic(('r1', 't2'), (0, 0, 0), None)
        self.assertEqual(calls, ['tilt_right'])

    def test_direct_command_bypasses_planner(self):
        ws, calls = FakeWS(), []
        planner = FakePlanner()
        h = HeadTools(ws, lambda now, pose: calls.append(pose) or None, planner=planner)
        h.receive('input.transcript.done', {'turn': 't1', 'text': '点一下头'})
        self.assertEqual(planner.calls, [])
        self.assertEqual(calls, ['nod'])
        self.assertEqual(h.guard.plan_prompt, '')
        h.receive('input.completed', {'outcome': 'response', 'run_id': 'r1', 'turn': 't1'})
        h.audio_start('r1')
        self.assertEqual(calls, ['nod'])

    def test_failed_confirmation_discards_preview(self):
        class PreviewOnly(FakePlanner):
            def plan(self, text, prior, commit=True):
                if commit:
                    raise RuntimeError('offline')
                return super().plan(text, prior, commit)
        calls = []
        h = HeadTools(FakeWS(), lambda now, pose: calls.append(pose), planner=PreviewOnly())
        h.receive('input.transcript.done', {'turn': 't1', 'text': '我有个神秘礼物'})
        h.receive('input.completed', {'outcome': 'response', 'run_id': 'r1', 'turn': 't1'})
        h.receive('response.created', {'run_id': 'r1', 'turn_id': 't1'})
        h.audio_start('r1')
        h.acoustic(('r1', 't1'), (0, 0, 0), None)
        self.assertEqual(calls, [])
        self.assertEqual(h.guard.plan_prompt, '')

    def test_default_moss_direct_command_without_planner(self):
        calls = []
        h = HeadTools(FakeWS(), lambda now, pose: calls.append(pose))
        h.receive('input.transcript.done', {'turn': 't1', 'text': '你点点头'})
        h.receive('input.completed', {'outcome': 'response', 'run_id': 'r1', 'turn': 't1'})
        self.assertEqual(h.guard.plan_prompt, '')
        self.assertEqual(calls, ['nod'])
        h.audio_start('r1')
        h.audio_start('r1')
        self.assertEqual(calls, ['nod'])

    def test_hold_blocks_even_if_model_requests_a_gesture(self):
        for text in ('别动头', '小鸭子你先别动头', '点点头，不对，别动头', '不要摇摇头', '先別動頭'):
            with self.subTest(text=text):
                calls = []
                h = HeadTools(FakeWS(), lambda now, pose: calls.append(pose))
                h.receive('input.transcript.done', {'turn': 't1', 'text': text})
                h.receive('input.completed', {'outcome': 'response', 'run_id': 'r1', 'turn': 't1'})
                h.receive('response.created', {'run_id': 'r1', 'turn_id': 't1'})
                h.audio_start('r1')
                h.receive('output.transcript.done', {
                    'run_id': 'r1', 'turn_id': 't1', 'text': '对，你说得没错。'})
                if text == '不要摇摇头':
                    self.assertEqual(h.replies['r1']['block'], 'cancel')
                else:
                    self.assertTrue(h.guard.locked)
                # Even a late, committed plan must not move a suppressed turn.
                h.replies['r1']['planned_pose'] = 'nod'
                self.assertIsNone(h.acoustic(('r1', 't1'), (1, 2, 3), None))
                self.assertEqual(calls, [])

    def test_planner_failure_falls_back_safely(self):
        class Broken:
            def plan(self, text, prior, commit=True):
                raise RuntimeError('offline')
        h = HeadTools(FakeWS(), lambda *_: None, planner=Broken())
        h.receive('input.transcript.done', {'turn': 't1', 'text': '你好'})
        h.receive('input.completed', {'outcome': 'response', 'run_id': 'r1', 'turn': 't1'})
        self.assertEqual(h.guard.plan_prompt, '')
        self.assertIsNone(h.replies['r1'].get('planned_pose'))

    def test_planner_settings_send_no_tool_and_include_plan(self):
        ws = FakeWS()
        s = SessionSettings(ws, lambda: dict(DEFAULT_SETTINGS), lambda **kw: None,
                            guard=HeadGuard())
        s.guard.plan_prompt = '本轮计划：好奇，歪头。'
        s.tick(0, starting=True)
        session = ws.events[0][1]['session']
        self.assertNotIn('tools', session)
        self.assertIn('本轮计划：好奇，歪头。', session['instructions'])
        self.assertNotIn('request_head_gesture', session['instructions'])


if __name__ == '__main__':
    unittest.main()
