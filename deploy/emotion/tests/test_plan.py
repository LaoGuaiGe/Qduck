import unittest

from deploy.emotion import plan


class PlanTests(unittest.TestCase):
    def test_valid_plan_carries_one_emotion_speech_and_action(self):
        p = plan.from_tool_args({
            'emotion': 'curious', 'intensity': 0.8, 'cause': '用户说准备了神秘礼物',
            'gesture': 'tilt', 'direction': 'right', 'timing': 'speech_start',
            'purpose': '好奇', 'speech_intent': '想看看是什么礼物', 'speech_style': 'playful',
        })
        self.assertEqual(p.emotion.name, 'curious')
        self.assertEqual(p.emotion.intensity, 0.8)
        self.assertEqual(p.gesture.pose(), 'tilt_right')
        self.assertEqual(p.speech.intent, '想看看是什么礼物')
        self.assertEqual(p.speech.style, 'playful')
        self.assertIn('emotion', p.as_dict())

    def test_no_gesture_is_allowed_for_plain_chat(self):
        p = plan.from_tool_args({'emotion': 'neutral', 'intensity': 0, 'cause': '',
                                 'gesture': 'none', 'speech_intent': '正常回答'})
        self.assertIsNone(p.gesture.pose())

    def test_invalid_or_out_of_range_values_are_safe(self):
        p = plan.from_tool_args({'emotion': 'happy', 'intensity': 9, 'cause': 'x',
                                 'gesture': 'nod', 'speech_intent': 'y'})
        self.assertEqual(p.emotion.intensity, 1.0)
        with self.assertRaises(ValueError):
            plan.from_tool_args({'emotion': 'angry', 'intensity': .5, 'cause': '',
                                 'gesture': 'none', 'speech_intent': 'x'})
        with self.assertRaises(ValueError):
            plan.from_tool_args({'emotion': 'happy', 'intensity': .5, 'cause': '',
                                 'gesture': 'look_side', 'speech_intent': 'x'})

    def test_direction_is_only_for_tilt_or_look(self):
        with self.assertRaises(ValueError):
            plan.from_tool_args({'emotion': 'happy', 'intensity': .5, 'cause': '',
                                 'gesture': 'nod', 'direction': 'left',
                                 'speech_intent': 'x'})
        p = plan.from_tool_args({'emotion': 'curious', 'intensity': .5, 'cause': '',
                                 'gesture': 'look_side', 'direction': 'left',
                                 'speech_intent': '看看左边'})
        self.assertEqual(p.gesture.pose(), 'look_left')

    def test_tool_schema_and_prompt_are_consistent(self):
        schema = plan.tool_schema('async_effect')
        self.assertEqual(schema['name'], 'plan_turn')
        self.assertEqual(schema['execution_mode'], 'async_effect')
        props = schema['parameters']['properties']
        self.assertEqual(set(props['emotion']['enum']), set(plan.EMOTIONS))
        self.assertEqual(set(props['gesture']['enum']), set(plan.GESTURES))
        self.assertIn('plan_turn', plan.PLAN_RULE)
        self.assertIn('sad', plan.PLAN_RULE)


if __name__ == '__main__':
    unittest.main()
