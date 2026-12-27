#!/usr/bin/env python3
"""Prepare or explicitly switch the existing robotd service to staged DoMi walking."""
import argparse
import fcntl
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import tomllib
import urllib.request


OVERRIDE = Path("/run/systemd/system/robotd.service.d/zz-domi-v2-walk.conf")
FORMAL_UNIT = "robotd.service"
FORMAL_CONFIG = Path("/etc/robot/robotd.toml")
FORMAL_EXEC = Path("/opt/robot/daemon/bin/robotd")
FORMAL_SOCKET = "/run/robotd.sock"


def checked(*command, **settings):
    return subprocess.run(command, check=True, timeout=35, **settings)


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def mainpid():
    status = checked("systemctl", "show", FORMAL_UNIT, "-p", "MainPID", "--value", capture_output=True, text=True)
    return int(status.stdout)


def running_as(target):
    pid = mainpid()
    if pid <= 1:
        return False
    try:
        return Path(f"/proc/{pid}/exe").readlink() == target and digest(Path(f"/proc/{pid}/exe")) == digest(target)
    except OSError:
        return False


def off_ready(require_imu):
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with local.open("http://127.0.0.1:9527/api/status", timeout=1.5) as response:
        report = json.load(response)
    state = report["state"]
    if state["policy"] != "xgo_off" or state["enabled"] is not False or report["enabled"] is not False:
        raise RuntimeError("Motor output must already be disabled")
    age = report["state_age_s"]
    if not isinstance(age, (int, float)) or not 0 <= age < 1:
        raise RuntimeError("The controller status is stale")
    if require_imu:
        health = report["health"]
        if health["imu"]["ready"] is not True or report["imu_ok"] is not True:
            raise RuntimeError("The IMU must be ready before activation")
        floor = tomllib.loads(FORMAL_CONFIG.read_text()).get("safety", {}).get("low_battery_voltage", 6.2)
        volts = health["battery"]["volts"]
        if not isinstance(volts, (int, float)) or not isfinite(volts) or volts <= floor:
            raise RuntimeError("The motor bus supply must be above the configured low-battery threshold")


def models_loaded(candidate):
    pid = mainpid()
    result = checked("journalctl", "--boot", "--no-pager", "--lines=150", "--output=cat",
                     f"_SYSTEMD_UNIT={FORMAL_UNIT}", f"_PID={pid}", capture_output=True, text=True)
    entries = result.stdout.splitlines()
    policies = candidate / "policies"
    walk = (str(policies), "line-5879.onnx", "robust-5500.onnx", "stand.onnx")
    if not any("DoMi walk policies loaded" in entry and all(path in entry for path in walk)
               for entry in entries):
        return False

    recovery = policies / "recovery"
    if not recovery.exists():
        return True
    directory_fields = {f"directory={recovery}", f'directory="{recovery}"'}
    return recovery.is_dir() and any(
        "DoMi recovery policies loaded" in entry
        and directory_fields.intersection(re.sub(r"\x1b\[[0-9;]*m", "", entry).split())
        for entry in entries
    )


def wait_for_off(target, require_imu):
    until = time.monotonic() + 15
    while time.monotonic() < until:
        if running_as(target):
            try:
                off_ready(require_imu)
                if not require_imu or models_loaded(target.parent.parent):
                    return
            except (OSError, KeyError, TypeError, ValueError, RuntimeError):
                pass
        time.sleep(0.2)
    raise RuntimeError("Service did not confirm the requested binary, models and disabled state")


def expected_override(candidate):
    return (
        "[Service]\n"
        "Environment=ROBOTD_CONTROL_PROFILE=xgoduck\n"
        f"Environment=ORT_DYLIB_PATH={candidate}/runtime/libonnxruntime.so.1.23.2\n"
        "ExecStart=\n"
        f"ExecStart={candidate}/bin/robotd --socket {FORMAL_SOCKET} --params {candidate}/config/robotd.toml "
        f"--domi-walk {candidate}/policies\n"
    )


def prepare(candidate):
    control = tomllib.loads(FORMAL_CONFIG.read_text())["control"]
    if control.get("strict_feedback") is not True or control.get("hz") != 50:
        raise RuntimeError("Existing configuration does not provide strict feedback at 50 Hz")
    if not (candidate / "bin/robotd").is_file():
        raise RuntimeError("Candidate package does not contain a live robotd")
    config = candidate / "config"
    config.mkdir(exist_ok=True, mode=0o700)
    temporary = config / ".robotd.toml.tmp"
    try:
        shutil.copyfile(FORMAL_CONFIG, temporary)
        temporary.replace(config / "robotd.toml")
    finally:
        temporary.unlink(missing_ok=True)
    print("candidate_config=prepared")


def apply(candidate):
    runtime_config = candidate / "config/robotd.toml"
    if digest(runtime_config) != digest(FORMAL_CONFIG):
        raise RuntimeError("The prepared configuration differs from the current formal configuration")
    if OVERRIDE.exists() or not running_as(FORMAL_EXEC):
        raise RuntimeError("An unexpected service override or running robotd was found")
    off_ready(require_imu=True)

    body = expected_override(candidate)
    OVERRIDE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=OVERRIDE.parent, prefix=".domi-override-") as staged:
        staged.write(body)
        staged.flush()
        os.link(staged.name, OVERRIDE)
    try:
        checked("systemctl", "daemon-reload")
        checked("systemctl", "restart", FORMAL_UNIT)
        wait_for_off(candidate / "bin/robotd", require_imu=True)
    except BaseException:
        if mainpid() > 1:
            off_ready(require_imu=False)
        stop_using_override(candidate)
        raise
    print("domi_walking_active=yes motor_output=disabled")


def stop_using_override(candidate):
    if not OVERRIDE.is_file() or OVERRIDE.read_text() != expected_override(candidate):
        raise RuntimeError("The current override is not the DoMi walking override")
    if mainpid() > 1:
        off_ready(require_imu=False)
    OVERRIDE.unlink()
    checked("systemctl", "daemon-reload")
    checked("systemctl", "restart", FORMAL_UNIT)
    wait_for_off(FORMAL_EXEC, require_imu=False)
    print("official_robotd_restored=yes motor_output=disabled")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "activate", "revert"))
    args = parser.parse_args()
    candidate = Path(__file__).resolve(strict=True).parent
    work = candidate.parent
    if (os.geteuid() != 0 or candidate.name != "candidate" or work.parent != Path("/root")
            or not re.fullmatch(r"domi-v2-walk\.[a-zA-Z0-9]{8}", work.name)):
        raise SystemExit("Invalid board workspace")
    if not (work / "baseline" / "VERIFIED").is_file():
        raise SystemExit("No verified board baseline")
    os.umask(0o077)
    try:
        with (work / "switch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if args.action != "revert":
                checked("sha256sum", "--check", "--status", "--strict", "SHA256SUMS", cwd=candidate)
            if args.action == "prepare":
                if OVERRIDE.exists():
                    raise RuntimeError("Cannot prepare configuration while an override exists")
                prepare(candidate)
            elif args.action == "activate":
                apply(candidate)
            else:
                if not OVERRIDE.exists() and running_as(FORMAL_EXEC):
                    print("official_robotd_already_running=yes")
                else:
                    stop_using_override(candidate)
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
