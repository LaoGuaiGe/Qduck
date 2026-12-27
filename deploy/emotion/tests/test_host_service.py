import unittest

from deploy.emotion.host_service import PlannerService
from deploy.emotion import plan


class FakePlanner:
    def analyze(self, text, prior):
        return plan.from_tool_args({
            'emotion': 'curious', 'intensity': 0.8, 'cause': '测试',
            'gesture': 'tilt', 'direction': 'right', 'speech_intent': '想追问',
        })


class HostServiceTests(unittest.TestCase):
    def test_plan_returns_one_plan_and_instruction(self):
        result = PlannerService(FakePlanner()).plan('神秘礼物')
        self.assertEqual(result['source'], 'semantic')
        self.assertEqual(result['plan']['emotion']['name'], 'curious')
        self.assertIn('不用再调用工具', result['instruction'])
        self.assertIn('歪头', result['hint'])

    def test_preview_does_not_commit_state_history_or_count(self):
        s = PlannerService(FakePlanner())
        preview = s.plan('神秘礼物', commit=False)
        self.assertEqual(preview['plan_requests'], 0)
        self.assertEqual(s.requests, {})
        self.assertEqual(s.history, {})
        self.assertEqual(s.states['default'].emotions, {})
        committed = s.plan('神秘礼物', commit=True)
        self.assertEqual(committed['plan_requests'], 1)
        self.assertEqual(committed['state']['dominant_emotion'], 'curious')

    def test_bad_input_is_rejected(self):
        s = PlannerService(FakePlanner())
        for value in ('', '   ', None, 'x' * 1001):
            with self.assertRaises(ValueError):
                s.plan(value)
        with self.assertRaises(ValueError):
            s.plan('x', 'not-a-state')

    def test_fallback_when_semantic_model_fails(self):
        class Broken:
            def analyze(self, text, prior):
                raise RuntimeError('model failed')
        result = PlannerService(Broken()).plan('我今天心情不好。')
        self.assertEqual(result['source'], 'fallback')
        self.assertEqual(result['plan']['emotion']['name'], 'caring')


if __name__ == '__main__':
    unittest.main()
