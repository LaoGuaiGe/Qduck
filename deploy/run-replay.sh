#!/bin/sh
set -eu
umask 077

candidate=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
work=$(dirname -- "$candidate")
test "$(id -u)" -eq 0
case "$work" in /root/domi-v2-walk.????????) ;; *) exit 2 ;; esac
test "$candidate" = "$work/candidate"
test -f "$work/baseline/VERIFIED"
(cd "$candidate" && sha256sum --check --strict --status SHA256SUMS)
(cd / && sha256sum --check --strict --status "$work/baseline/files.sha256")

run=$(mktemp -d "$work/replay.XXXXXXXX")
jail="$run/jail"
install -d -m 755 "$jail/bin" "$jail/lib/aarch64-linux-gnu" "$jail/runtime" "$jail/policies"
install -m 755 "$candidate/bin/domi-walk-replay" "$jail/bin/domi-walk-replay"
install -m 755 /lib/ld-linux-aarch64.so.1 "$jail/lib/ld-linux-aarch64.so.1"
for name in libc.so.6 libdl.so.2 libgcc_s.so.1 libm.so.6 libpthread.so.0 librt.so.1 libstdc++.so.6; do
    install -m 644 "/lib/aarch64-linux-gnu/$name" "$jail/lib/aarch64-linux-gnu/$name"
done
install -m 644 "$candidate"/runtime/*.so* "$jail/runtime"
install -m 644 "$candidate"/policies/*.onnx "$candidate/policies/motion.json" "$jail/policies"
test ! -e "$jail/dev"
test ! -e "$jail/run"
test ! -e "$jail/proc"

pid=$(systemctl show robotd.service --property=MainPID --value)
started=$(date +%s%N)
timeout -k 3s 90s env -i \
    LD_LIBRARY_PATH=/runtime:/lib/aarch64-linux-gnu \
    ORT_DYLIB_PATH=/runtime/libonnxruntime.so.1.23.2 \
    /usr/bin/nice -n 15 /usr/bin/unshare --net \
    /usr/sbin/chroot --userspec=65534:65534 --groups=65534 \
    "$jail" /bin/domi-walk-replay --policies /policies \
    <"$candidate/input/observations.jsonl" >"$run/replay.jsonl" 2>"$run/replay.log"
finished=$(date +%s%N)

test "$pid" = "$(systemctl show robotd.service --property=MainPID --value)"
(cd "$candidate" && sha256sum --check --strict --status SHA256SUMS)
(cd "$work/baseline" && sha256sum --check --strict --status SHA256SUMS)
(cd / && sha256sum --check --strict --status "$work/baseline/files.sha256")
python3 -B "$candidate/verify-replay.py" "$candidate/input/observations.jsonl" "$run/replay.jsonl" \
    --calibration /etc/robot/visual_calibration.json >"$run/summary.txt"
cat "$run/summary.txt"
printf 'replay_evidence=%s total_ms=%s official_robotd_pid=%s\n' "$run" "$(((finished-started)/1000000))" "$pid"
