import unittest

from deploy.k230d_live import direct_pose


class DirectCommandTests(unittest.TestCase):
    def test_natural_nod_forms(self):
        for text in ('点头', '点点头', '你点点头', '小鸭子，点点头',
                     '点一点头', '点了点头', '点个头', '点一下头', '你给他点点头',
                     '我让你点点头'):
            with self.subTest(text=text):
                self.assertEqual(direct_pose(text), 'nod')

    def test_natural_shake_forms(self):
        for text in ('摇头', '摇摇头', '你摇摇头', '摇一摇头', '摇了摇头',
                     '摇了下头', '摇了摇你的头', '你给他摇摇头', '给我摇摇头'):
            with self.subTest(text=text):
                self.assertEqual(direct_pose(text), 'shake')

    def test_natural_tilt_forms(self):
        for text in ('歪头', '歪歪头', '歪一歪头', '歪歪脑袋', '你歪歪头',
                     '向右歪头', '把头往右歪'):
            with self.subTest(text=text):
                self.assertEqual(direct_pose(text), 'tilt_right' if '右' in text else 'tilt_left')

    def test_questions_are_not_commands(self):
        for text in ('你会点头吗', '点头是什么意思', '为什么摇头', '你歪头干嘛'):
            with self.subTest(text=text):
                self.assertIsNone(direct_pose(text))


if __name__ == '__main__':
    unittest.main()
