#!/bin/sh
set -eu
umask 077

test "$(id -u)" -eq 0
test "$(uname -m)" = aarch64
test "$(tr -d '\000' </proc/device-tree/model)" = 'Quectel PI M2 RK3576 Board'

pid=$(systemctl show robotd.service --property=MainPID --value)
test "$pid" -gt 1
cmp -s "/proc/$pid/exe" /opt/robot/daemon/bin/robotd
systemctl is-active --quiet robotd.service

work=$(mktemp -d /root/domi-v2-walk.XXXXXXXX)
printf 'work=%s\n' "$work"
mkdir -m 700 "$work/baseline"

set -- \
    opt/robot/daemon \
    etc/robot/robotd.toml \
    etc/robot/visual_calibration.json \
    etc/robot/scs_joint_gains.json \
    etc/robot/zero_pos.json \
    etc/robot/calibration_speed_restore.json \
    etc/robot/calibration-backups \
    etc/systemd/system/robotd.service \
    etc/systemd/system/robotd.service.d

cd /
find "$@" -type f -print0 | sort -z | xargs -0 sha256sum >"$work/baseline/files.sha256"
tar --acls --xattrs --numeric-owner -cf "$work/baseline/robotd.tar" "$@"
tar --compare --numeric-owner -f "$work/baseline/robotd.tar" >"$work/baseline/compare.log" 2>&1
sha256sum --check --strict --status "$work/baseline/files.sha256"
test "$pid" = "$(systemctl show robotd.service --property=MainPID --value)"
cmp -s "/proc/$pid/exe" /opt/robot/daemon/bin/robotd

cd "$work/baseline"
sha256sum robotd.tar files.sha256 > SHA256SUMS
sha256sum --check --strict --status SHA256SUMS
touch VERIFIED
printf 'baseline=verified files=%s robotd_pid=%s bytes=%s\n' \
    "$(wc -l < files.sha256)" "$pid" "$(stat -c %s robotd.tar)"
