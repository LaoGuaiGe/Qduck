"""Unified per-turn behaviour plan shared by emotion, speech and action.

The realtime model may deliver this through one tool call.  This module only
validates/normalises the plan; it never executes a gesture or changes safety.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json

EMOTIONS = ('neutral', 'happy', 'curious', 'confused', 'proud', 'sad', 'caring', 'annoyed')
GESTURES = ('none', 'nod', 'tilt', 'shake', 'look_side')
DIRECTIONS = ('left', 'right')
SPEECH_STYLES = ('natural', 'warm', 'playful', 'excited', 'gentle', 'firm')
TIMINGS = ('speech_start', 'after_speech', 'none')


@dataclass(frozen=True)
class Emotion:
    name: str
    intensity: float

    def __post_init__(self):
        if self.name not in EMOTIONS:
            raise ValueError('unknown emotion')
        if not (0.0 <= self.intensity <= 1.0):
            raise ValueError('intensity out of range')


@dataclass(frozen=True)
class Gesture:
    type: str = 'none'
    direction: str | None = None
    timing: str = 'speech_start'
    purpose: str = ''

    def __post_init__(self):
        if self.type not in GESTURES:
            raise ValueError('unknown gesture')
        if self.type == 'look_side':
            if self.direction not in DIRECTIONS:
                raise ValueError('look_side needs direction')
        elif self.type == 'tilt':
            if self.direction is not None and self.direction not in DIRECTIONS:
                raise ValueError('invalid tilt direction')
        elif self.direction is not None:
            raise ValueError('direction only for tilt/look_side')
        if self.timing not in TIMINGS:
            raise ValueError('unknown timing')

    def pose(self) -> str | None:
        if self.type == 'none':
            return None
        if self.type == 'tilt':
            return 'tilt_' + (self.direction or 'left')
        if self.type == 'look_side':
            return 'look_' + self.direction
        return self.type


@dataclass(frozen=True)
class Speech:
    intent: str
    style: str = 'natural'
    text: str = ''

    def __post_init__(self):
        if not self.intent or len(self.intent) > 80:
            raise ValueError('speech intent required')
        if self.style not in SPEECH_STYLES:
            raise ValueError('unknown speech style')
        if len(self.text) > 200:
            raise ValueError('speech text too long')


@dataclass(frozen=True)
class TurnPlan:
    emotion: Emotion
    speech: Speech
    gesture: Gesture
    intent: str = ''
    requires_feedback: bool = False
    cause: str = ''

    def as_dict(self) -> dict:
        return asdict(self)


def from_tool_args(arguments, intent: str = '') -> TurnPlan:
    """Parse the flat ``plan_turn`` tool arguments into one validated plan."""
    if isinstance(arguments, str):
        if len(arguments) > 1024:
            raise ValueError('plan too long')
        arguments = json.loads(arguments)
    if not isinstance(arguments, dict):
        raise ValueError('plan must be an object')
    allowed = {'emotion', 'intensity', 'cause', 'gesture', 'direction',
               'speech_intent', 'speech_style', 'timing', 'purpose', 'text'}
    if set(arguments) - allowed:
        raise ValueError('unknown plan field')
    try:
        intensity = max(0.0, min(1.0, float(arguments.get('intensity', 0.0))))
    except (TypeError, ValueError):
        intensity = 0.0
    emotion = Emotion(arguments.get('emotion', 'neutral'), intensity)
    gesture_type = arguments.get('gesture', 'none')
    if gesture_type not in ('tilt', 'look_side') and arguments.get('direction') is not None:
        raise ValueError('direction only for tilt/look_side')
    speech = Speech(str(arguments.get('speech_intent') or '自然回应'),
                    arguments.get('speech_style', 'natural'),
                    str(arguments.get('text') or ''))
    direction = arguments.get('direction') if gesture_type in ('look_side', 'tilt') else None
    gesture = Gesture(gesture_type, direction,
                      arguments.get('timing', 'speech_start' if gesture_type != 'none' else 'none'),
                      str(arguments.get('purpose') or '')[:80])
    cause = str(arguments.get('cause') or '')[:120]
    return TurnPlan(emotion, speech, gesture, intent, False, cause)


def tool_schema(execution_mode: str = 'sync') -> dict:
    if execution_mode not in ('sync', 'async_query', 'async_effect'):
        raise ValueError('unknown execution mode')
    return {
        'type': 'function',
        'name': 'plan_turn',
        'description': (
            '先决定这一轮小鸭的情绪、说话意图和身体动作，再开口。'
            '情绪、说话和动作必须同一意图；情绪影响动作和语气。'
        ),
        'parameters': {
            'type': 'object', 'additionalProperties': False,
            'required': ['emotion', 'intensity', 'gesture', 'speech_intent', 'cause'],
            'properties': {
                'emotion': {'type': 'string', 'enum': list(EMOTIONS)},
                'intensity': {'type': 'number', 'minimum': 0, 'maximum': 1},
                'cause': {'type': 'string', 'maxLength': 120},
                'gesture': {'type': 'string', 'enum': list(GESTURES)},
                'direction': {'type': 'string', 'enum': list(DIRECTIONS)},
                'speech_intent': {'type': 'string', 'maxLength': 80},
                'speech_style': {'type': 'string', 'enum': list(SPEECH_STYLES)},
                'timing': {'type': 'string', 'enum': list(TIMINGS)},
                'purpose': {'type': 'string', 'maxLength': 80},
            },
        },
        'execution_mode': execution_mode,
        'read_only': False,
    }


PLAN_RULE = (
    '每次回复前先调用 plan_turn，决定这一轮的情绪、说话意图和动作；调用之前不要说话。'
    'emotion 填此刻真实的主导情绪，intensity 填 0-1，cause 用一句短话说明原因；'
    'gesture 用 nod 表示认同/鼓励，tilt 表示好奇/关心，shake 表示否定/小脾气，'
    'look_side 表示注意/寻找，不需要动作时填 none；direction 只在 look_side 时填。'
    'speech_intent 写这一轮想表达的意思，speech_style 选自然/温和/俏皮/兴奋/轻柔/坚定。'
    '被捉弄、期待落空时会委屈（sad），被安慰后逐渐恢复开心，不要一键清空。'
    '动作要符合情绪和语义；普通聊天可以没有动作。'
    '不要读出工具名、情绪名、动作名、旁白或括号说明；只有确认身体真的做了才可以说做了。'
)
