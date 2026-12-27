import unittest

from deploy.emotion.state import EmotionState


def p(name, intensity, cause=''):
    return {'emotion': {'name': name, 'intensity': intensity}, 'cause': cause}


class StateTests(unittest.TestCase):
    def test_emotion_chain_keeps_residue_and_decays(self):
        s = EmotionState(now=1000)
        s.apply_plan(p('curious', 0.8, '神秘礼物'), now=1000)
        self.assertEqual(s.dominant(), 'curious')
        self.assertGreater(s.mood, 60)
        s.apply_plan(p('sad', 0.6, '被骗'), now=1010)
        self.assertEqual(s.dominant(), 'sad')
        self.assertGreater(s.emotions['curious'], 0.4)
        s.apply_plan(p('happy', 0.62, '被哄'), now=1020)
        self.assertEqual(s.dominant(), 'happy')
        self.assertGreater(s.emotions['sad'], 0.3)
        s.decay(now=1320)
        self.assertLess(s.emotions.get('sad', 0), 0.3)
        self.assertEqual(len(s.causes), 3)
        self.assertEqual(s.prior()['dominant_emotion'], s.dominant())

    def test_empty_state_is_neutral_and_causes_bounded(self):
        s = EmotionState(now=0)
        self.assertEqual(s.dominant(), 'neutral')
        for i in range(12):
            s.apply_plan(p('happy', 0.5, f'c{i}'), now=i)
        self.assertLessEqual(len(s.causes), 8)
        snap = s.snapshot()
        self.assertIn('mood', snap)
        self.assertIn('emotions', snap)


if __name__ == '__main__':
    unittest.main()
