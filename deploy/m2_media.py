"""M2 media devices. ALSA owns audio routing and a UVC node supplies video."""
from array import array
from contextlib import contextmanager
import os
from pathlib import Path
import re
import threading

from deploy.k230d_camera import SharedCamera
from deploy.k230d_live import VIDEO, helper
from deploy.moss_live import LiveError


class M2Audio:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = self.closed = False
        self.live_step = 3

    @staticmethod
    def available():
        try:
            devices = Path('/proc/asound/pcm').read_text(encoding='ascii', errors='replace')
        except OSError:
            return False
        return all(re.search(rf'\b{kind}\s+[1-9]', devices)
                   for kind in ('capture', 'playback'))

    @contextmanager
    def reserve_live(self):
        with self.lock:
            if self.active or self.closed:
                raise LiveError('busy')
            self.active = True
        try:
            yield
        finally:
            with self.lock:
                self.active = False

    @contextmanager
    def live_speaker(self):
        # The duplex helper owns the ALSA device for the duration of the call.
        yield

    def live_gain(self):
        # Use the board's ALSA capture gain configured outside the conversation.
        pass

    def live_volume(self, step):
        if type(step) is not int or not 0 <= step <= 15:
            raise LiveError('invalid')
        with self.lock:
            self.live_step = step

    def scale_playback(self, pcm):
        with self.lock:
            step = self.live_step
        if step == 15:
            return pcm
        if step == 0:
            return bytes(len(pcm))
        samples = array('h', pcm)
        return array('h', (int(value * step / 15) for value in samples)).tobytes()

    def shutdown(self):
        with self.lock:
            self.closed = True


class M2Camera(SharedCamera):
    def __init__(self):
        super().__init__(lambda stats: helper(VIDEO, stats),
                         lambda stats: helper(VIDEO, stats, preview_jpeg=True))

    @staticmethod
    def available():
        configured = os.environ.get('EASYDUCK_M2_CAMERA')
        if configured:
            return Path(configured).is_char_device()
        for node in Path('/sys/class/video4linux').glob('video*'):
            try:
                if ((node / 'device/driver').resolve(strict=True).name == 'uvcvideo'
                        and (Path('/dev') / node.name).is_char_device()):
                    return True
            except OSError:
                continue
        return False


def make_media():
    return M2Audio(), M2Camera()
