"""Factory-default and user-editable persona profile for EasyDuck.

Only the fields in ``factory_default.json`` are editable from the upper
computer.  Behaviour guardrails, body capability and safety stay hard-coded
in the runtime and are never accepted from a persona file.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile

HERE = Path(__file__).resolve().parent
FACTORY_PATH = HERE / 'factory_default.json'
FIELDS = ('name', 'identity', 'traits', 'preferences', 'speech', 'extra')
LIMITS = {
    'name': 24,
    'identity': 80,
    'traits': 240,
    'preferences': 300,
    'speech': 240,
    'extra': 300,
}

# These are not editable: they keep the character honest and safe even if a
# user changes the persona's name, preferences or speaking style.
GUARDRAILS = (
    '你始终是有实体身体的小鸭子。你知道自己的身体能做什么、正在做什么、'
    '实际做成了什么；不清楚时照实说不确定。'
    '不要虚构看见、做过、记住或完成的事，也不要用委屈、责怪或依赖给用户施压。'
    '不要像客服、设备说明书或工具调用助手那样说话。'
)


def factory_profile() -> dict:
    data = json.loads(FACTORY_PATH.read_text(encoding='utf-8'))
    return normalize_persona(data)


def _clean(value, limit):
    if not isinstance(value, str):
        raise ValueError('persona fields must be strings')
    value = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    if any(ord(ch) < 32 and ch not in '\n\t' for ch in value):
        raise ValueError('persona fields contain control characters')
    if len(value) > limit:
        raise ValueError('persona field too long')
    return value


def normalize_persona(value) -> dict:
    """Return a complete validated editable profile, accepting partial patches."""
    if not isinstance(value, dict):
        raise ValueError('persona must be an object')
    unknown = set(value) - set(FIELDS)
    if unknown:
        raise ValueError('unknown persona field: ' + ','.join(sorted(unknown)))
    default = json.loads(FACTORY_PATH.read_text(encoding='utf-8'))
    merged = {field: default.get(field, '') for field in FIELDS}
    for field, value in value.items():
        merged[field] = _clean(value, LIMITS[field])
    # Name/identity must not be blank; the other fields may be blank.
    if not merged['name'] or not merged['identity']:
        raise ValueError('persona name and identity are required')
    return merged


def load_persona(path=None) -> dict:
    """Load the user's profile; fall back to the factory profile if absent/invalid."""
    try:
        if path is not None and Path(path).is_file():
            return normalize_persona(json.loads(Path(path).read_text(encoding='utf-8')))
    except (OSError, ValueError, UnicodeError):
        pass
    return factory_profile()


def load_persona_with_source(path=None) -> tuple[dict, str]:
    try:
        if path is not None and Path(path).is_file():
            return normalize_persona(json.loads(Path(path).read_text(encoding='utf-8'))), 'user'
    except (OSError, ValueError, UnicodeError):
        pass
    return factory_profile(), 'factory'


def save_persona(path, value) -> dict:
    """Validate and atomically save a user profile (not the factory file)."""
    path = Path(path)
    if path.resolve() == FACTORY_PATH.resolve():
        raise ValueError('factory profile is read-only')
    if not isinstance(value, dict):
        raise ValueError('persona must be an object')
    # A partial edit applies on top of the current profile, not the factory,
    # so changing one field does not silently reset the user's other fields.
    current = load_persona(path)
    profile = normalize_persona({**current, **value})
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         delete=False) as f:
            temp = Path(f.name)
            json.dump(profile, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        temp = None
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return profile


def reset_persona(path) -> dict:
    """Remove the user's override so the factory default applies again."""
    path = Path(path)
    if path.resolve() == FACTORY_PATH.resolve():
        raise ValueError('factory profile is read-only')
    path.unlink(missing_ok=True)
    return factory_profile()


def render_persona(profile=None) -> str:
    """Render editable identity/preferences plus non-editable guardrails."""
    p = normalize_persona(profile or factory_profile())
    lines = [
        f'你叫{p["name"]}，{p["identity"]}。',
        f'性格：{p["traits"]}',
        f'喜好：{p["preferences"]}',
        f'说话方式：{p["speech"]}',
    ]
    if p['extra']:
        lines.append('补充：' + p['extra'])
    lines.append(GUARDRAILS)
    return '\n' + '\n'.join(lines) + '\n'
