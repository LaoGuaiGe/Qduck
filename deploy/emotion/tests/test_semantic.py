import importlib.util
import unittest

from deploy.emotion import plan


@unittest.skipUnless(importlib.util.find_spec('sentence_transformers'), 'PC semantic prototype deps absent')
class SemanticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from deploy.emotion.semantic import SemanticPlanner
        try:
            cls.p = SemanticPlanner()
        except Exception as exc:
            raise unittest.SkipTest('cached bge-small-zh unavailable: ' + str(exc))

    def test_cached_model_classifies_requirement_examples(self):
        cases = {
            '我今天终于拿到比赛第一名了。': 'celebrate',
            '我今天心情不好。': 'user_sad',
            '我给你准备了一个神秘礼物。': 'gift',
            '骗你的，其实什么都没有。': 'trick',
            '你是一只笨鸭子。': 'tease',
            '我发现一块会发光的石头。': 'curious',
            '九加六等于几？': 'factual',
            '你刚才是不是有点委屈呀？': 'recall',
            '在吗？': 'greet',
            '我不难过。': 'positive',
        }
        for text, label in cases.items():
            self.assertEqual(self.p.classify(text)[0], label, text)

    def test_continuity_and_actions(self):
        curious = {'dominant_emotion': 'curious', 'emotions': {'curious': 0.8},
                   'cause': '听到有神秘礼物'}
        sad = self.p.analyze('骗你的，其实什么都没有。', curious)
        self.assertEqual(sad.emotion.name, 'sad')
        self.assertEqual(sad.gesture.pose(), 'shake')
        prior = {'dominant_emotion': 'sad', 'emotions': {'sad': 0.6}, 'cause': '被捉弄'}
        comforted = self.p.analyze('好啦，真的有，是一颗小草莓。', prior)
        self.assertEqual(comforted.emotion.name, 'happy')
        self.assertEqual(comforted.gesture.pose(), 'tilt_left')
        recall = self.p.analyze('你刚才是不是有点委屈呀？', prior)
        self.assertEqual(recall.emotion.name, 'sad')
        self.assertEqual(recall.gesture.pose(), 'tilt_left')

    def test_plain_and_negated_sentences(self):
        self.assertEqual(self.p.analyze('九加六等于几？').gesture.pose(), None)
        self.assertEqual(self.p.analyze('今天天气不错').emotion.name, 'neutral')
        self.assertEqual(self.p.analyze('我不难过。').emotion.name, 'happy')


if __name__ == '__main__':
    unittest.main()
