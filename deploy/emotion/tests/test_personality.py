import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from deploy.emotion import personality as persona
from deploy.emotion.config import PersonaStore
from deploy.k230d_live import SessionSettings, DEFAULT_SETTINGS, Live, HeadGuard, VOICE_RULE


class PersonaTests(unittest.TestCase):
    def test_factory_profile_is_complete_and_rendered(self):
        p = persona.factory_profile()
        self.assertEqual(set(p), set(persona.FIELDS))
        self.assertEqual(p['name'], 'EasyDuck')
        text = persona.render_persona(p)
        self.assertIn('一只有真实身体的小鸭子', text)
        self.assertIn('活泼、机灵、好奇、亲人', text)
        self.assertIn('不要虚构看见、做过、记住或完成的事', text)

    def test_user_profile_save_load_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'emotion-persona.json'
            self.assertEqual(persona.load_persona(path)['name'], 'EasyDuck')
            custom = dict(persona.factory_profile(), name='小黄', traits='安静但很机灵', extra='喜欢晒太阳')
            saved = persona.save_persona(path, custom)
            self.assertEqual(saved['name'], '小黄')
            loaded, source = persona.load_persona_with_source(path)
            self.assertEqual(source, 'user')
            self.assertEqual(loaded['extra'], '喜欢晒太阳')
            # A partial update keeps the other fields.
            persona.save_persona(path, {'preferences': '喜欢草莓'})
            loaded, source = persona.load_persona_with_source(path)
            self.assertEqual(source, 'user')
            self.assertEqual(loaded['name'], '小黄')
            self.assertEqual(loaded['preferences'], '喜欢草莓')
            self.assertEqual(persona.reset_persona(path)['name'], 'EasyDuck')
            self.assertFalse(path.exists())
            self.assertEqual(persona.load_persona_with_source(path), (persona.factory_profile(), 'factory'))

    def test_invalid_profile_falls_back_or_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'emotion-persona.json'
            path.write_text(json.dumps({'name': '', 'traits': 'x'}), encoding='utf-8')
            self.assertEqual(persona.load_persona(path)['name'], 'EasyDuck')
            for bad in ({'unknown': 'x'}, {'name': ''}, {'name': 'a' * 25},
                        {'traits': 'a' * 241}, {'traits': 'bad\x00'}):
                with self.assertRaises(ValueError):
                    persona.save_persona(path, bad)
            self.assertEqual(persona.load_persona(path)['name'], 'EasyDuck')

    def test_factory_file_is_not_user_writable(self):
        with self.assertRaises(ValueError):
            persona.save_persona(persona.FACTORY_PATH, persona.factory_profile())


class SettingsPersonaTests(unittest.TestCase):
    class WS:
        def __init__(self):
            self.events = []
        def event(self, name, **data):
            self.events.append((name, data))

    def _settings(self, head, custom):
        ws = self.WS()
        s = SessionSettings(ws, lambda: dict(DEFAULT_SETTINGS), lambda **kw: None, guard=HeadGuard() if head else None,
                            persona=dict(persona.factory_profile(), **custom))
        s.tick(0, starting=True)
        return ws.events, s

    def test_persona_is_present_even_without_head_tools(self):
        events, _ = self._settings(False, {'name': '小黄', 'traits': '安静但机灵'})
        instructions = events[0][1]['session']['instructions']
        self.assertIn('你叫小黄', instructions)
        self.assertIn('安静但机灵', instructions)
        self.assertNotIn('request_head_gesture', instructions)

    def test_custom_persona_uses_local_head_control_without_tools(self):
        events, _ = self._settings(True, {'name': '小黄', 'extra': '最喜欢草莓'})
        session = events[0][1]['session']
        self.assertIn('你叫小黄', session['instructions'])
        self.assertIn('最喜欢草莓', session['instructions'])
        self.assertIn(VOICE_RULE, session['instructions'])
        self.assertNotIn('request_head_gesture', session['instructions'])
        self.assertNotIn('tools', session)


class PersonaStoreTests(unittest.TestCase):
    def test_store_snapshot_save_reset_and_live_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'emotion-persona.json'
            store = PersonaStore(path)
            snap = store.snapshot()
            self.assertEqual(snap['source'], 'factory')
            self.assertEqual(snap['profile']['name'], 'EasyDuck')
            snap = store.save({'name': '小黄', 'extra': '喜欢晒太阳'})
            self.assertEqual(snap['source'], 'user')
            self.assertEqual(snap['profile']['name'], '小黄')
            live = Live(None, settings_path=Path(tmp) / 'conversation-settings.json', persona_path=path)
            self.assertEqual(live.persona_snapshot()['profile']['name'], '小黄')
            live.save_persona({'speech': '慢一点，短一点'})
            self.assertEqual(live.persona_snapshot()['profile']['speech'], '慢一点，短一点')
            self.assertEqual(live.persona['name'], '小黄')
            reset = live.reset_persona()
            self.assertEqual(reset['source'], 'factory')
            self.assertEqual(reset['profile']['name'], 'EasyDuck')


if __name__ == '__main__':
    unittest.main()
