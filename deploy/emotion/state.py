"""Continuous, decaying emotion state for one EasyDuck user.

This is deliberately independent of the model and hardware.  The PC host
service owns it for the prototype; later it can be moved to the board or kept
in the upper computer without changing the planner contract.
"""
from __future__ import annotations

import math
import time

HALF_LIVES = {
    'mood_seconds': 3 * 3600,
    'energy_seconds': 30 * 60,
    'attention_seconds': 2 * 60,
    'emotion_seconds': 5 * 60,
}
VALENCE = {'happy': 0.9, 'proud': 0.8, 'curious': 0.2, 'caring': 0.3,
           'neutral': 0.0, 'confused': -0.1, 'sad': -0.8, 'annoyed': -0.5}
MAX_CAUSES = 8


def _half(value, seconds, half_life, baseline=0.0):
    return baseline + (value - baseline) * (0.5 ** (seconds / half_life))


class EmotionState:
    def __init__(self, now=None):
        self.mood = 60.0
        self.energy = 0.65
        self.attention = 0.80
        self.emotions = {}
        self.causes = []
        self.last_actions = []
        self.updated_at = time.time() if now is None else float(now)

    def decay(self, now=None):
        now = time.time() if now is None else float(now)
        dt = max(0.0, now - self.updated_at)
        if dt <= 0:
            return self
        self.mood = _half(self.mood, dt, HALF_LIVES['mood_seconds'], 60.0)
        self.energy = max(0.0, min(1.0, _half(self.energy, dt, HALF_LIVES['energy_seconds'], 0.65)))
        self.attention = max(0.0, min(1.0, _half(self.attention, dt, HALF_LIVES['attention_seconds'], 0.80)))
        self.emotions = {
            k: v * (0.5 ** (dt / HALF_LIVES['emotion_seconds']))
            for k, v in self.emotions.items()
            if v * (0.5 ** (dt / HALF_LIVES['emotion_seconds'])) >= 0.02
        }
        self.updated_at = now
        return self

    def apply_plan(self, plan: dict, now=None):
        now = time.time() if now is None else float(now)
        self.decay(now)
        e = plan.get('emotion') or {}
        name, intensity = e.get('name'), e.get('intensity')
        if name and isinstance(intensity, (int, float)):
            intensity = max(0.0, min(1.0, float(intensity)))
            # Old feelings persist at 70% rather than being reset to zero.
            self.emotions = {k: v * 0.7 for k, v in self.emotions.items()}
            self.emotions[name] = max(self.emotions.get(name, 0.0), intensity)
        if name:
            cause = str(plan.get('cause') or '')
            if cause:
                self.causes.append({'emotion': name, 'intensity': float(intensity or 0.0),
                                    'cause': cause[:120], 'at': now})
                self.causes = self.causes[-MAX_CAUSES:]
        self.mood = max(0.0, min(100.0, 60.0 + 20.0 * sum(
            VALENCE.get(k, 0.0) * v for k, v in self.emotions.items())))
        self.attention = min(1.0, max(0.3, 0.80 + 0.15 * (
            self.emotions.get('curious', 0.0) + self.emotions.get('caring', 0.0))))
        self.updated_at = now
        return self

    def dominant(self):
        if not self.emotions:
            return 'neutral'
        name, value = max(self.emotions.items(), key=lambda item: item[1])
        return name if value >= 0.1 else 'neutral'

    def prior(self):
        last = self.causes[-1] if self.causes else {}
        return {'dominant_emotion': self.dominant(), 'emotions': dict(self.emotions),
                'cause': last.get('cause', '')}

    def snapshot(self):
        return {
            'mood': round(self.mood, 1), 'energy': round(self.energy, 3),
            'attention': round(self.attention, 3), 'emotions': dict(self.emotions),
            'dominant_emotion': self.dominant(), 'causes': list(self.causes),
            'last_actions': list(self.last_actions), 'updated_at': self.updated_at,
        }
