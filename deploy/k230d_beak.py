"""Causal beak hints from already played 16 kHz PCM. No access to the audio queue."""
from math import isfinite


class Beak:
    """One instance per player. Reset on silence, interruption or a new reply."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._older = self._previous = self._body = self._mouth = 0.
        self._peak = 1600.
        self._voiced = self._bridge = 0

    def update(self, rms, count):
        """Return a 0..0.6 hint for this DAC report (1..320 new samples)."""
        if not 0 < count <= 320 or not isfinite(rms) or rms < 0:
            self.reset()
            return 0.
        dt = count / 320.

        # Require adjacent voiced windows to open. Bridge a single dropout
        # only while open. A short final packet cannot pose as a full window.
        self._voiced = min(640, self._voiced + count) if rms > 440 else 0
        level = min(rms, self._previous)
        # One dropout spans two adjacent pairs. Only a new, intact pair
        # can re-arm the bridge, so alternating clicks cannot sustain it.
        if level > 440:
            self._bridge = 2
        elif self._mouth and self._bridge:
            self._bridge -= 1
            level = min(self._older, max(rms, self._previous))
        if not self._mouth and self._voiced < 400:
            level = 0.
        self._older, self._previous = self._previous, rms

        # Track the local vowel peak. Forget it faster in a pause so a soft
        # phrase after a loud one can still open. Never amplify room tone.
        decay = .80 if level < .26 * self._peak else .97
        self._peak = max(1600., level, self._peak * (1. - dt * (1. - decay)))
        floor = max(440., .21 * self._peak)
        x = max(0., (level - floor) / (self._peak - floor))

        # Accent the start of a syllable and ease back on a held vowel.
        target = min(.6, max(0., .74 * x - .39 * self._body))
        self._body += dt * (.18 if x > self._body else .36) * (x - self._body)
        delta = target - self._mouth
        if not x:
            self._mouth = max(0., self._mouth - .33 * dt)
        elif abs(delta) > .025 or not target:
            step = (.89 if delta > 0 else .76) * delta
            self._mouth += dt * max(-.33, min(.40, step))
        if self._mouth < .025:
            self._mouth = 0.
        return self._mouth
