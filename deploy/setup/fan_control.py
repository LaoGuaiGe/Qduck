"""Persistent settings for the M2's shared fan PWM output."""

import json
import logging
import os
import tempfile
import threading
from pathlib import Path


HWMON_ROOT = Path("/sys/bus/platform/devices/pwm-fan/hwmon")
DEFAULT_SETTINGS = {"enabled": True, "speed": 100}
MIN_SPEED = 50
MAX_SPEED = 100


class FanError(Exception):
    pass


def valid_settings(enabled, speed):
    return type(enabled) is bool and type(speed) is int and MIN_SPEED <= speed <= MAX_SPEED


class FanControl:
    def __init__(self, state_dir, hwmon_root=HWMON_ROOT):
        self.path = Path(state_dir) / "fan.json"
        self.hwmon_root = Path(hwmon_root)
        self.lock = threading.Lock()

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if valid_settings(data["enabled"], data["speed"]):
                return {"enabled": data["enabled"], "speed": data["speed"]}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return DEFAULT_SETTINGS.copy()

    def _device(self):
        for device in self.hwmon_root.glob("hwmon*"):
            # The stock temperature-driven kernel does not expose this attribute.
            if (device / "pwm1_protection").is_file():
                return device
        raise OSError("Manual PWM is unavailable")

    @staticmethod
    def _write(device, settings):
        speed = settings["speed"] if settings["enabled"] else 0
        pwm = (speed * 255 + 99) // 100
        (device / "pwm1").write_text(f"{pwm}\n", encoding="ascii")

    @staticmethod
    def _status(device, settings):
        pwm = int((device / "pwm1").read_text(encoding="ascii"))
        protection = int((device / "pwm1_protection").read_text(encoding="ascii"))
        return {
            "available": True,
            **settings,
            "output": round(pwm * 100 / 255),
            "protection": bool(protection),
        }

    def restore(self):
        with self.lock:
            if not self.path.exists():
                return
            try:
                device = self._device()
                self._write(device, self._load())
            except OSError:
                logging.warning("Unable to restore the saved fan settings")

    def status(self):
        with self.lock:
            try:
                return self._status(self._device(), self._load())
            except (OSError, ValueError):
                return {"available": False}

    def update(self, enabled, speed):
        if not valid_settings(enabled, speed):
            raise FanError("风扇转速须在 50% 至 100% 之间。")
        settings = {"enabled": enabled, "speed": speed}
        with self.lock:
            try:
                device = self._device()
                self._save(device, settings)
                return self._status(device, settings)
            except (OSError, ValueError) as error:
                raise FanError("风扇设置暂不可用，请稍后重试。") from error

    def _save(self, device, settings):
        previous = self._load()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        stream = tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                json.dump(settings, stream)
                stream.flush()
                os.fsync(stream.fileno())
            self._write(device, settings)
            try:
                temporary.replace(self.path)
            except OSError:
                self._write(device, previous)
                raise
        finally:
            temporary.unlink(missing_ok=True)
