"""Causal playback observer. The voice thread never waits for analysis."""
from collections import deque
import math
from pathlib import Path
import sys
import threading
import time

from deploy.k230d_trace import trace


class AcousticFeatures:
    """The original B+ analyzer, preserving its phase across utterances."""
    def __init__(self, source=None, seed=1):
        import ctypes as c
        if source is None:
            name = 'prosody.dll' if sys.platform == 'win32' else 'libprosody.so'
            source = Path(__file__).resolve().with_name(name)
        self.lib = c.CDLL(str(source))
        self.lib.prosody_size.argtypes = ()
        self.lib.prosody_size.restype = c.c_size_t
        self.reset_fn = self.lib.prosody_reset
        self.reset_fn.argtypes = (c.c_void_p, c.c_int)
        self.reset_fn.restype = None
        self.push = self.lib.prosody_push
        self.push.argtypes = (c.c_void_p, c.POINTER(c.c_int16), c.c_int, c.POINTER(c.c_float))
        self.push.restype = None
        size = self.lib.prosody_size()
        if not 0 < size <= 131072:
            raise ValueError('prosody state')
        self.state = c.create_string_buffer(size)
        self.pcm = (c.c_int16 * 320)()
        self.values = (c.c_float * 8)()
        self.copy = c.memmove
        self.reset_fn(self.state, seed)

    def reset(self):
        self.reset_fn(self.state, 0)

    def read(self, raw):
        if not 0 < len(raw) <= 640 or len(raw) % 2:
            raise ValueError('mono PCM16')
        self.copy(self.pcm, raw, len(raw))
        self.push(self.state, self.pcm, len(raw)//2, self.values)
        audio = tuple(self.values)
        if not all(map(math.isfinite, audio)):
            raise ValueError('nonfinite acoustic measurement')
        return audio


def _clip(x, limit=1.):
    return min(limit, max(-limit, x))


class Rhythm:
    """Follow changes in energy and register, not a repeating head trajectory."""
    def __init__(self):
        self.fast = self.slow = self.stress = self.base_stress = 0.
        self.pitch = self.register = self.turn = 0.
        self.output = [0., 0., 0.]

    def follow(self, audio, n=320):
        pitch, yaw, roll, hz, rms, accent, pause, _ = audio
        dt = n / 320.
        voice = rms >= 490 and pause == 0
        energy = min(1., max(0., 1.9*(rms-260)/(rms+1300))) if voice else 0.
        self.fast += (.58 if energy > self.fast else .26)*dt*(energy-self.fast)
        self.slow += .073*dt*(self.fast-self.slow)
        self.stress += .39*dt*((accent if voice else 0.)-self.stress)
        self.base_stress += .085*dt*(self.stress-self.base_stress)
        if voice and 75 <= hz <= 400:
            if not self.register:
                self.register = self.pitch = hz
            self.pitch += .19*dt*_clip(hz-self.pitch, .34*self.pitch)
            self.register += .023*dt*(self.pitch-self.register)
        tone = _clip(3.1*(self.pitch-self.register)/max(self.register, 1.))
        beat = self.fast-self.slow
        emphasis = self.stress-self.base_stress
        # Modulate the original B+ sway by changing energy and stress. A
        # sustained vowel loses its sway even while the DSP phase advances.
        life = min(1., 1.8*abs(beat) + 1.35*abs(emphasis))
        sway = min(1., life*(.85 + 2.4*self.stress))
        self.turn += .115*dt*(tone*self.fast-self.turn)
        fade = min(1., max(0., (220.-pause)/180.))
        targets = (7.4*beat + 3.6*emphasis - 4.2*tone*self.fast + .28*pitch*life,
                   4.55*self.turn + 1.05*yaw*sway,
                   -2.18*self.turn + 1.12*roll*sway)
        for i, limit in enumerate((6.7, 7.6, 3.1)):
            rate = (.41, .21, .27)[i]
            if pause:
                rate = max(.34, rate)
            slew = (1.6, .8, .6)[i]
            step = _clip(rate*(_clip(targets[i]*fade, limit)-self.output[i]), slew)
            self.output[i] += dt*step
            if pause:
                # Leave enough travel to reach zero without a final jump.
                self.output[i] = _clip(self.output[i], slew*max(0., (220.-pause)/20.))
        if pause >= 220:
            self.output[:] = (0., 0., 0.)
            self.fast = self.slow = self.stress = self.base_stress = self.turn = 0.
            self.pitch = self.register
        # Voice eligibility and a tilt-side hint. Neither authorizes a gesture.
        return tuple(self.output), (voice, self.turn + .06*yaw)


class Prosody:
    """Bounded worker with no access to the robot, speaker or voice connection."""
    def __init__(self):
        self._closed = self._failed = False
        self._epoch = self._dropped = 0
        self._pending = deque(maxlen=4)
        self._frames = ()
        self._ready = threading.Event()
        self._report = None
        self._seed = 2 + time.monotonic_ns() % 2147483646
        trace.emit('event_mode', version=4, continuous=True, cloud_gestures=False,
                   seed=self._seed)
        try:
            threading.Thread(target=self._work, name='voice-events', daemon=True).start()
        except Exception as exc:
            self._disable(exc)

    def _disable(self, exc):
        self._failed = True
        self._pending.clear()
        self._frames = ()
        if not self._closed:
            trace.emit('dsp_error', error=type(exc).__name__)

    def feed(self, pair, start, pcm):
        # This hook runs after the original speaker send. Do not wait for analysis.
        if self._closed or self._failed or not 0 < len(pcm) <= 640 or len(pcm) % 2:
            return
        if len(self._pending) == self._pending.maxlen:
            self._dropped += 1
        self._pending.append((self._epoch, pair, start, bytes(pcm), time.monotonic()))
        self._ready.set()

    def sample(self, pair, played):
        # Only cues belonging to samples the DAC has consumed are eligible.
        if self._closed or self._failed:
            return None, None
        now = time.monotonic()
        report = self._report
        log = report is None or report[0] != pair or played - report[1] >= 1280
        newest = angles = cue = None
        for epoch, key, end, done, audio, pose, hint in reversed(self._frames):
            if (epoch != self._epoch or key != pair or not 0 <= played-end < 1280
                    or not 0 <= now - done < .32):
                continue
            newest, angles, cue = (audio, end), list(pose), hint
            break
        if log:
            self._report = pair, played
            info = {}
            if newest is not None:
                (_, _, _, f0, rms, accent, pause, phrase), end = newest
                info = dict(f0=round(f0,1), rms=round(rms), accent=round(accent,3),
                            pause_ms=round(pause), phrase=round(phrase),
                            sway_deg=tuple(round(a,3) for a in angles),
                            lag_ms=round((played-end)/16,1))
            trace.emit('prosody', run=pair[0], turn_id=pair[1], played=played,
                       fresh=newest is not None, dropped=self._dropped, **info)
        return angles, cue

    def clear(self):
        self._epoch += 1
        self._pending.clear()
        self._frames = ()
        self._report = None

    def close(self):
        self._closed = True
        self.clear()
        self._ready.set()

    def _work(self):
        try:
            engine = AcousticFeatures(seed=self._seed)
            expected = None
            rhythm = None
            while not self._closed:
                self._ready.wait()
                self._ready.clear()
                while not self._closed:
                    try:
                        epoch, pair, start, raw, queued = self._pending.popleft()
                    except IndexError:
                        break
                    if epoch != self._epoch or time.monotonic() - queued >= .08:
                        self._dropped += 1
                        continue
                    if expected != (epoch, pair, start):
                        engine.reset()
                        rhythm = Rhythm()
                    n = len(raw)//2
                    audio = engine.read(raw)
                    angles, cue = rhythm.follow(audio, n)
                    expected = epoch, pair, start+n
                    if self._closed or epoch != self._epoch:
                        continue
                    row = epoch, pair, start+n, time.monotonic(), audio, angles, cue
                    self._frames = (*self._frames[-19:], row)
        except Exception as exc:
            self._disable(exc)
