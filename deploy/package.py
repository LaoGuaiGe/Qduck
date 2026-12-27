#!/usr/bin/env python3
"""Build the isolated DoMi application and replay archive."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import tarfile


POLICIES = ("line-5879.onnx", "robust-5500.onnx", "stand.onnx", "motion.json")
RECOVERY_ROLES = {
    "PARENT": "QDuck-V2-Getup-General.onnx",
    "STAY": "QDuck-V2-Stand.onnx",
    "WALK": "QDuck-V2-Prefall-Walk.onnx",
    "expert": "QDuck-V2-Getup-RearBrake.onnx",
    "base_rear": "QDuck-V2-Getup-Rear.onnx",
    "rule": "landing-rule.json",
    "ready": "front-handoff.json",
}
ORT_LIBS = ("libonnxruntime.so.1.23.2", "libonnxruntime_providers_shared.so")


def require_arm64_elf(file: Path):
    with file.open("rb") as stream:
        header = stream.read(20)
    if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\xb7\x00":
        raise SystemExit(f"Expected Linux AArch64 ELF: {file.name}")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def recovery_payload(directory: Path):
    manifest = (directory / "roles.json").read_bytes()
    specification = json.loads(manifest)
    roles = specification.get("roles") if isinstance(specification, dict) else None
    if not isinstance(roles, dict) or roles.keys() != RECOVERY_ROLES.keys():
        raise SystemExit("Unexpected roles in recovery/roles.json")

    files = {"roles.json": manifest, "runtime.py": (directory / "runtime.py").read_bytes()}
    for role, name in RECOVERY_ROLES.items():
        entry = roles[role]
        if not isinstance(entry, dict) or entry.get("file") != name:
            raise SystemExit(f"Unexpected recovery file for role {role}")
        expected = entry.get("sha256")
        data = (directory / name).read_bytes()
        if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected) or sha(data) != expected:
            raise SystemExit(f"Recovery SHA256 mismatch: {name}")
        files[name] = data
    return {f"policies/recovery/{name}": (data, 0o644) for name, data in files.items()}


def pack(output: Path, contents):
    manifest = "".join(f"{sha(data)}  {name}\n" for name, (data, _) in sorted(contents.items()))
    entries = {**contents, "SHA256SUMS": (manifest.encode(), 0o644)}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("wb") as archive, gzip.GzipFile(filename="", mode="wb", fileobj=archive, mtime=0) as zipped:
        with tarfile.open(mode="w", fileobj=zipped, format=tarfile.USTAR_FORMAT) as tar:
            for name, (data, mode) in sorted(entries.items()):
                item = tarfile.TarInfo(name)
                item.size = len(data)
                item.mode = mode
                tar.addfile(item, io.BytesIO(data))
    checksum = hashlib.sha256()
    with output.open("rb") as archive:
        for block in iter(lambda: archive.read(1024 * 1024), b""):
            checksum.update(block)
    digest = checksum.hexdigest()
    output.with_suffix(output.suffix + ".sha256").write_text(f"{digest}  {output.name}\n", encoding="ascii")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", required=True, type=Path)
    parser.add_argument("--policies", required=True, type=Path)
    parser.add_argument("--reference-sha256", required=True, type=Path)
    parser.add_argument("--ort-dir", required=True, type=Path)
    parser.add_argument("--observations", required=True, type=Path)
    parser.add_argument("--robotd", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    expected = dict((name.lstrip("*"), digest) for digest, name in
                    (row.split(maxsplit=1) for row in args.reference_sha256.read_text().splitlines() if row.strip()))
    contents = {}
    for name in POLICIES:
        data = (args.policies / name).read_bytes()
        if not re.fullmatch(r"[a-f0-9]{64}", expected.get(name, "")) or sha(data) != expected[name]:
            raise SystemExit(f"Reference SHA256 mismatch: {name}")
        contents[f"policies/{name}"] = (data, 0o644)

    recovery = args.policies / "recovery"
    if recovery.exists():
        contents.update(recovery_payload(recovery))

    require_arm64_elf(args.replay)
    contents["bin/domi-walk-replay"] = (args.replay.read_bytes(), 0o755)
    if args.robotd:
        require_arm64_elf(args.robotd)
        contents["bin/robotd"] = (args.robotd.read_bytes(), 0o755)
    for name in ORT_LIBS:
        file = args.ort_dir / name
        require_arm64_elf(file)
        contents[f"runtime/{name}"] = (file.read_bytes(), 0o644)

    data = args.observations.read_bytes()
    if not data.strip():
        raise SystemExit("No replay observations")
    contents["input/observations.jsonl"] = (data, 0o644)
    for name in ("run-replay.sh", "verify-replay.py", "switch-walking.py"):
        contents[name] = ((Path(__file__).parent / name).read_bytes().replace(b"\r\n", b"\n"), 0o755)
    pack(args.output, contents)


if __name__ == "__main__":
    main()
