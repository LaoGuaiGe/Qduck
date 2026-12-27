"""LushanPi Lite onboard microphone, HT6872 speaker and EasyDuck voice."""
from array import array
from contextlib import ExitStack, contextmanager
import ctypes
import fcntl
from importlib import import_module
import os
from pathlib import Path
import secrets
import select
import subprocess
import threading
import time
import wave
from zipfile import BadZipFile, ZipFile

from calibration import k230d_gpio as gpio
from deploy.moss_live import LiveError
from web.intercom import Intercom, IntercomError, PACKET, PCM

speech = import_module('deploy.network-access.network_access')
CARD = 'K230I2SINNO'
BANK = Path('/var/lib/robot/sounds/wheee')
CAPTURE_VOLUME = 'ADC Digital Capture Volume'
PLAYBACK_VOLUME = 'PCM Playback Volume'
PLAYBACK_SWITCH = 'PCM Playback Switch'
BINARY = ('/api/intercom/listen', '/api/intercom/talk', '/api/intercom/close')


def available():
    try:
        return (Path('/proc/device-tree/model').read_bytes().rstrip(b'\0') == gpio.MODEL
                and Path('/proc/asound/card0/id').read_text().strip() == CARD
                and all(Path('/usr/bin', name).is_file() for name in ('arecord', 'aplay', 'amixer')))
    except OSError:
        return False


@contextmanager
def amplifier():
    with gpio.pads() as pad:
        if gpio.mux(pad, gpio.AMP_EN) & 0x3fff != 0x018f:
            raise OSError('Unexpected K230D amplifier pad configuration')
    try:
        with gpio.output(gpio.AMP_EN) as line:
            fcntl.ioctl(line, 0xc040b409, bytes([1]) + bytes(63))
            yield
    except RuntimeError as error:
        raise OSError('K230D amplifier unavailable') from error


@contextmanager
def speaker():
    """Open once per takeover. A cold K230D codec needs about 300 ms."""
    alsa = ctypes.CDLL('libasound.so.2')
    pcm = ctypes.c_void_p()
    if alsa.snd_pcm_open(ctypes.byref(pcm), b'plughw:0,0', 0, 0) < 0:
        raise OSError('K230D playback busy')
    try:
        # S16_LE, RW_INTERLEAVED, mono. Match the live microphone's clock.
        if alsa.snd_pcm_set_params(pcm, 2, 3, 1, 16000, 1, 30000) < 0:
            raise OSError('K230D playback setup failed')

        def write(block):
            frames = len(block) // 2
            n = alsa.snd_pcm_writei(pcm, block, frames)
            if n < 0 and alsa.snd_pcm_recover(pcm, n, 1) >= 0:
                n = alsa.snd_pcm_writei(pcm, block, frames)
            if n != frames:
                raise OSError('K230D playback interrupted')

        with amplifier():
            yield write
    finally:
        alsa.snd_pcm_close(pcm)


def address_pcm(address):
    # Pre-rendered eSpeak NG Mandarin, mono 16 kHz S16_LE. Only the digits
    # need assembling. Keep the original phrases, port and pauses.
    bank = Path(__file__).with_name('network-access') / 'k230d-zh.zip'
    with ZipFile(bank) as clips:
        yield bytes(160 * 32)  # Allow the amplifier to settle before speech.
        for text, pause_ms in speech.speech_segments(address):
            name = text + '.s16le'
            if name in clips.namelist():
                yield clips.read(name)
            else:
                yield bytes(60 * 32).join(clips.read(d + '.s16le') for d in text.split())
            yield bytes(pause_ms * 32)


def voice():
    # The little speaker barely reproduces the low sweep of the start clip.
    # Start on the same bank's sustained note. Read 10 ms at a time.
    letter = secrets.choice('abcdef')
    with wave.open(str(BANK / f'wheee_loop_{letter}.wav'), 'rb') as clip:
        if (clip.getnchannels(), clip.getframerate(), clip.getsampwidth()) != (1, 48000, 2):
            raise ValueError('Unexpected voice format')
        while True:
            data = clip.readframes(480)
            if len(data) < 960:
                clip.rewind()
                data += clip.readframes(480 - len(data) // 2)
            if len(data) != 960:
                raise ValueError('Incomplete voice clip')
            raw = array('h', data)
            # Downsample the 48 kHz bank to the codec's 16 kHz stream.
            yield [(x + y + z) / 3 for x, y, z in zip(raw[::3], raw[1::3], raw[2::3])]


class Audio(Intercom):
    """Allow calls while listening. Intercom speech takes the speaker exclusively."""
    def __init__(self):
        super().__init__(None)  # Web host/origin and HTTPS login checked by Handler.
        self.amp = ExitStack()
        self.restore_adc = None
        self.wake = threading.Event()
        self.playback = threading.Lock()
        self.talking = False
        self.controlled = False
        self.live = False
        self.live_step = None
        self.live_output = False
        try:
            initial, enabled = self._output_values()
            self.live_step = int(initial) // 3 if enabled == 'on' else 0
        except (ValueError, OSError, IndexError, subprocess.SubprocessError):
            pass
        self.command = (0, 0)
        self.connection = ('', None)
        self.worker = threading.Thread(target=self._voice, name='duck-voice', daemon=True)
        self.worker.start()

    @contextmanager
    def reserve_live(self):
        with self.lock:
            if self.live or self.token or self.stop.is_set():
                raise LiveError('busy')
            self.live = True
        self.wake.set()
        try:
            yield
        finally:
            self.live = False
            self.wake.set()

    def _output_values(self):
        return tuple(self._mixer('cget', name, card=CARD).rsplit(': values=', 1)[1].split()[0]
                     for name in (PLAYBACK_VOLUME, PLAYBACK_SWITCH))

    def _set_output(self, raw, enabled):
        if enabled == 'off':
            self._mixer('cset', PLAYBACK_SWITCH, 'off', card=CARD)
        self._mixer('cset', PLAYBACK_VOLUME, raw, card=CARD)
        if enabled == 'on':
            self._mixer('cset', PLAYBACK_SWITCH, 'on', card=CARD)

    def live_volume(self, step):
        # 3 dB per hardware step. Zero additionally disables DAC playback.
        if type(step) is not int or not 0 <= step <= 15:
            raise LiveError('invalid')
        with self.speaker_lock:
            if self.live_output:
                self._set_output(str(3 * step), 'on' if step else 'off')
            self.live_step = step

    @contextmanager
    def live_speaker(self):
        with self.playback:
            value = self._mixer('cget', CAPTURE_VOLUME, card=CARD)
            saved = value.rsplit(': values=', 1)[-1].split()[0]
            output = self._output_values()
            try:
                with amplifier():
                    yield
            finally:
                with self.speaker_lock:
                    self.live_output = False
                    try:
                        self._set_output(*output)
                    finally:
                        self._mixer('cset', CAPTURE_VOLUME, saved, card=CARD)

    def live_gain(self):
        # Codec resets the ADC gain when capture starts.
        self._mixer('cset', CAPTURE_VOLUME, '205,205', card=CARD)
        with self.speaker_lock:
            if self.live_step is not None:
                self._set_output(str(3*self.live_step), 'on' if self.live_step else 'off')
            self.live_output = True

    def _configure_mic(self, gain):
        if self.live:
            raise IntercomError(409, 'intercom_busy')
        self.usb_audio = None
        if not available():
            raise OSError('No K230D codec')

    def _stop_process(self, drain=False):
        try:
            super()._stop_process(drain)
        finally:
            try:
                self.amp.close()
            except OSError:
                print('K230D amplifier release failed', flush=True)
            if self.talking:
                self.talking = False
                self.wake.set()
            if self.restore_adc is not None:
                value, self.restore_adc = self.restore_adc, None
                try:
                    self._mixer('cset', CAPTURE_VOLUME, value, card=CARD)
                except (OSError, subprocess.SubprocessError):
                    print('Could not restore K230D capture volume', flush=True)

    def _switch(self, mode):
        if self.mode == mode and self.process.poll() is None:
            return
        self._stop_process(drain=mode == 'listen')
        if mode == 'listen':
            # The Lite board's analog microphone is the right channel only.
            gain = self._mixer('cget', CAPTURE_VOLUME, card=CARD)
            self.restore_adc = gain.rsplit(': values=', 1)[1].split()[0]
            self.settling = 2
            args = ('arecord', '-q', '-D', 'hw:0,0', '-t', 'raw', '-f', 'S16_LE',
                    '-r', '16000', '-c', '2', '--period-time=20000', '--buffer-time=80000')
            self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, bufsize=0)
            os.set_blocking(self.process.stdout.fileno(), False)
        else:
            self.talking = True
            self.amp.enter_context(self.playback)
            self.amp.enter_context(amplifier())
            args = ('aplay', '-q', '-D', 'plughw:0,0', *PCM)
            self.process = subprocess.Popen(args, stdin=subprocess.PIPE,
                                            stdout=subprocess.DEVNULL, bufsize=0)
            os.set_blocking(self.process.stdin.fileno(), False)
        self.mode = mode

    def _record(self):
        fd = self.process.stdout.fileno()
        deadline = time.monotonic() + .25
        while len(self.received) < 2 * PACKET:
            remain = deadline - time.monotonic()
            if remain <= 0 or not select.select([fd], [], [], remain)[0]:
                return b''
            data = os.read(fd, 2 * PACKET - len(self.received))
            if not data:
                raise OSError('K230D capture ended')
            self.received.extend(data)
        raw = array('h', self.received)
        self.received.clear()
        if self.settling:
            # The driver resets ADC gain on stream start. Drop the startup transient.
            if self.settling == 2:
                self._mixer('cset', CAPTURE_VOLUME, '205,205', card=CARD)
                if select.select([fd], [], [], 0)[0]:
                    os.read(fd, 8192)
            self.settling -= 1
            return b''
        return raw[1::2].tobytes()

    def control(self, active):
        self.controlled = active
        if not active:
            self.call(0)
        self.wake.set()

    def call(self, level):
        # Only publish the latest command. Never wait on ALSA in the control path.
        self.command = (time.monotonic() + .35, level * level) if level else (0, 0)

    def network(self, address, link):
        # Called by the HTTPS listener. Never wait on sound or hold up DHCP.
        if self.connection != (address, link):
            self.connection = (address, link)
        if address:
            self.wake.set()

    def _idle(self):
        return not (self.controlled or self.token or self.talking or self.live or self.stop.is_set())

    def _announce(self, address):
        connection = self.connection
        if connection[0] != address or not self._idle():
            return False
        try:
            with self.playback:
                if not self._idle():
                    return False
                with speaker() as write:
                    for chunk in address_pcm(address):
                        for pos in range(0, len(chunk), 320):
                            if self.connection is not connection or not self._idle():
                                return False
                            write(chunk[pos:pos + 320])
            return True
        except (OSError, KeyError, ValueError, BadZipFile):
            print('K230D address announcement unavailable', flush=True)
            return False

    def _voice(self):
        seen = None
        # A web-only restart can carry over the current announcement. A new
        # link (even at the same IP) must still announce as usual.
        resumed = os.environ.pop('EASYDUCK_RESUME_ANNOUNCED_IP', '')
        while not self.stop.is_set():
            self.wake.wait()
            self.wake.clear()
            if self.stop.is_set():
                return
            if self.connection is not seen:
                seen = self.connection
                # Windows hotspots can use link-local fallback while DHCP is pending.
                wait = 12 if seen[0].startswith('169.254.') else 3
                announcer = speech.Announcer(self._announce, stable_seconds=wait, startup_seconds=0)
                if seen[0]:
                    announcer.announced, resumed = resumed, ''
            announcer.tick(seen[0], idle=self._idle())
            while self.controlled and not self.talking and not self.live and not self.stop.is_set():
                try:
                    with self.playback:
                        if not self.talking and not self.live:
                            self._ride()
                except (OSError, EOFError, wave.Error, ValueError):
                    print('K230D voice playback unavailable', flush=True)
                    self.stop.wait(1)

    def _ride(self):
        silence = bytes(320)
        note = None
        with speaker() as write:
            while self.controlled and not self.talking and not self.live and not self.stop.is_set():
                deadline, volume = self.command
                if time.monotonic() >= deadline:
                    if note is not None:
                        note.close()
                        note = None
                    write(silence)
                    continue
                first = note is None
                if first:
                    note = voice()
                block = array('h', (int(x * volume) for x in next(note)))
                if first:
                    # Avoid a click at an arbitrary phase without a long fade-in.
                    for i in range(32):
                        block[i] = block[i] * i // 32
                write(block.tobytes())

    def shutdown(self):
        self.stop.set()
        self.wake.set()
        super().shutdown()
        self.worker.join(1)
