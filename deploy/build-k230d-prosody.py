"""Prepare the K230D AI speech analysis library in an external factory input tree."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
LIB = "opt/easyduck-k230d/deploy/libprosody.so"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("external_inputs", type=Path)
    parser.add_argument("--zig", default="zig", help="Path to Zig 0.14.1")
    args = parser.parse_args()
    external = args.external_inputs.resolve()
    target = external / LIB
    if target.is_symlink() or not target.resolve().is_relative_to(external):
        parser.error("Invalid library path in external inputs")
    manifest = json.loads((ROOT / "deploy/factory/inputs.json").read_text(encoding="utf-8"))
    expected = manifest["external"][LIB]["sha256"]
    if target.exists():
        if not target.is_file() or hashlib.sha256(target.read_bytes()).hexdigest() != expected:
            parser.error(f"Existing file differs. Use a fresh external input tree. {target}")
        print(f"Verified {expected}  {target}")
        return

    zig = shutil.which(args.zig)
    if not zig or subprocess.check_output([zig, "version"], text=True).strip() != "0.14.1":
        parser.error("The approved K230D library requires Zig 0.14.1")
    zig = str(Path(zig).resolve())
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=external) as temp:
        output = Path(temp) / target.name
        # Freestanding RV64GC DSP, with no C runtime dependency.
        features = [arg for feature in ("m", "a", "f", "d", "c", "zicsr", "zifencei")
                    for arg in ("-target-feature", "+" + feature)]
        subprocess.run([
            zig, "-cc1", "-triple", "riscv64-unknown-linux-gnu", "-emit-obj",
            "-target-abi", "lp64d", *features, "-std=c11", "-Wall", "-Wextra",
            "-Werror", "-O3", "-mrelocation-model", "pic", "-pic-level", "2",
            "-ffreestanding", "-ffp-contract=off", "-fvisibility=hidden",
            str(ROOT / "deploy/k230d_prosody.c"), "-o", "prosody.o",
        ], cwd=temp, check=True)
        subprocess.run([
            zig, "ld.lld", "-shared", "-s", "--no-undefined",
            "-soname", target.name, "-o", target.name, "prosody.o",
        ], cwd=temp, check=True)
        data = output.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        parser.error(f"Library checksum mismatch. Expected {expected}, got {actual}")
    with target.open("xb") as dest:
        dest.write(data)
    print(f"Verified {actual}  {target}")


if __name__ == "__main__":
    main()
