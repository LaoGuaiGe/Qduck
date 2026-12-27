#!/usr/bin/env python3
"""Install only the verified candidate archive in the dedicated board workspace."""
import argparse
import fcntl
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
from time import time_ns


def publish(work, temp, incoming, refresh):
    candidate = work / "candidate"
    previous_archive = work / "incoming.tar.gz"
    if not candidate.exists():
        temp.rename(candidate)
        if incoming != previous_archive:
            incoming.rename(previous_archive)
        return
    if not refresh:
        raise SystemExit("Candidate already exists. Retain it before staging another.")
    override = Path("/run/systemd/system/robotd.service.d/zz-domi-v2-walk.conf")
    pid = int(subprocess.check_output(["systemctl", "show", "robotd.service", "--value", "-p", "MainPID"]))
    if override.exists() or Path(f"/proc/{pid}/exe").readlink() != Path("/opt/robot/daemon/bin/robotd"):
        raise SystemExit("Refresh requires the formal robotd to be running")
    before = (candidate / "SHA256SUMS").read_text().splitlines()
    after = (temp / "SHA256SUMS").read_text().splitlines()
    for label, lines in (("previous", before), ("next", after)):
        if not any(line.endswith("  bin/robotd") for line in lines):
            raise SystemExit(f"Missing {label} robotd in manifest")
    unchanged = set(line for line in before if not line.endswith("  bin/robotd")) == set(
        line for line in after if not line.endswith("  bin/robotd"))
    archive = work / f"candidate-retained-{time_ns()}"
    archive.mkdir(mode=0o700)
    previous_archive.rename(archive / previous_archive.name)
    try:
        candidate.rename(archive / candidate.name)
        temp.rename(candidate)
        incoming.rename(previous_archive)
    except OSError:
        if (archive / candidate.name).exists():
            if candidate.exists():
                candidate.rename(temp)
            (archive / candidate.name).rename(candidate)
        (archive / previous_archive.name).rename(previous_archive)
        raise
    print(f"retained={archive} only_robotd_differs={str(unchanged).lower()} official_robotd_pid={pid}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("work", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    if work.parent != Path("/root") or not re.fullmatch(r"domi-v2-walk\.[a-zA-Z0-9]{8}", work.name):
        raise SystemExit("Invalid board workspace")
    if not (work / "baseline" / "VERIFIED").is_file():
        raise SystemExit("No verified board baseline")
    archive_path = work / ("incoming.next.tar.gz" if args.refresh else "incoming.tar.gz")
    with archive_path.open("rb") as archive:
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
    if digest != args.sha256:
        raise SystemExit("Candidate archive SHA256 mismatch")
    temp = Path(tempfile.mkdtemp(prefix="staging-", dir=work))
    try:
        with tarfile.open(archive_path, mode="r:gz") as archive:
            for member in archive.getmembers():
                if not member.isfile():
                    raise SystemExit("Unexpected non-file archive member")
            archive.extractall(temp, filter="data")
        subprocess.run(["sha256sum", "--check", "--status", "--strict", "SHA256SUMS"],
                       check=True, cwd=temp)
        lock_path = work / "switch.lock"
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            publish(work, temp, archive_path, args.refresh)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    print(f"candidate=verified sha256={digest}")


if __name__ == "__main__":
    main()
