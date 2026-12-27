#!/bin/sh
# Use the SDK's Linux AArch64 compiler or a native build on the target architecture.
set -eu
out=${1:?supply a build output directory}
cc=${CC:-aarch64-linux-gnu-gcc}
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT

"$cc" -std=gnu11 -O2 -Wall -Wextra -Werror -DEASYDUCK_MEDIA_M2 -s \
    "$here/k230d_live_audio.c" -o "$tmp/k230d-live-audio" -ldl
"$cc" -std=gnu11 -O2 -Wall -Wextra -Werror -s \
    "$here/m2_live_camera.c" -o "$tmp/k230d-live-camera"
# GCC can inline AArch64 sqrtf without the libm/errno fallback.
"$cc" -std=c11 -O3 -Wall -Wextra -Werror -fPIC -ffreestanding -fno-math-errno \
    -ffp-contract=off -fvisibility=hidden -shared -nostdlib -Wl,--no-undefined,-soname,libprosody.so \
    -s "$here/k230d_prosody.c" -o "$tmp/libprosody.so"

mkdir -p "$out"
install -m 0755 "$tmp/k230d-live-audio" "$tmp/k230d-live-camera" "$out/"
install -m 0644 "$tmp/libprosody.so" "$out/"
