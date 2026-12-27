import unittest

from deploy.emotion import perception


class PerceptionTests(unittest.TestCase):
    def check(self, text, prior, emotion, gesture):
        p = perception.analyze(text, prior)
        self.assertEqual(p.emotion.name, emotion, text)
        self.assertEqual(p.gesture.pose(), gesture, text)
        return p

    def test_requirement_examples(self):
        self.check('我今天终于拿到比赛第一名了。', None, 'proud', 'nod')
        self.check('我终于学会游泳了。', None, 'proud', 'nod')
        self.check('我今天心情不好。', None, 'caring', 'tilt_left')
        self.check('今天比赛输了。', None, 'caring', 'tilt_left')
        self.check('我给你准备了一个神秘礼物。', None, 'curious', 'tilt_right')
        self.check('我发现一块会发光的石头。', None, 'curious', 'tilt_right')
        self.check('你是一只笨鸭子。', None, 'annoyed', 'shake')
        self.check('你今天真可爱。', None, 'happy', 'nod')
        self.check('九加六等于几？', None, 'neutral', None)
        self.check('中国的首都是哪里？', None, 'neutral', None)
        self.check('在吗？', None, 'happy', 'nod')

    def test_continuity_and_comfort_keep_residue(self):
        curious = {'dominant_emotion': 'curious', 'emotions': {'curious': 0.8},
                   'cause': '听到有神秘礼物'}
        sad = self.check('骗你的，其实什么都没有。', curious, 'sad', 'shake')
        self.assertEqual(sad.intent, 'tricked')
        prior = {'dominant_emotion': 'sad', 'emotions': {'sad': 0.6, 'curious': 0.2},
                 'cause': '被捉弄'}
        comforted = self.check('好啦，真的有，是一颗小草莓。', prior, 'happy', 'tilt_left')
        self.assertEqual(comforted.intent, 'comforted')
        self.assertIn('小委屈', comforted.speech.intent + comforted.cause)
        self.check('你刚才是不是有点委屈呀？', prior, 'sad', 'tilt_left')

    def test_negation_and_plain_chat_do_not_force_actions(self):
        self.check('我不难过。', None, 'neutral', None)
        self.check('你猜我买了什么？', None, 'curious', 'tilt_right')
        self.check('你真好', None, 'happy', 'nod')
        self.check('明天要考试了，好紧张。', None, 'caring', 'tilt_left')
        p = perception.analyze('普通聊聊天', None)
        self.assertEqual(p.emotion.name, 'neutral')
        self.assertIsNone(p.gesture.pose())

    def test_instruction_is_one_plan_and_does_not_claim_action(self):
        p = perception.analyze('我给你准备了一个神秘礼物。', None)
        text = perception.plan_instruction(p)
        self.assertIn('情绪=好奇', text)
        self.assertIn('歪头', text)
        self.assertIn('不用再调用工具', text)
        self.assertNotIn('已经做了', text)


if __name__ == '__main__':
    unittest.main()
