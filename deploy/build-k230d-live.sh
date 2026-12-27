#!/bin/sh
# Linux cross-build for development. Factory builds require the approved hashes.
set -eu
out=${1:?supply an output directory outside the source tree}
here=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
ca=${CA_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}
cc=${CC:-riscv64-unknown-linux-gnu-gcc}
test -s "$ca"
grep -q '^-----BEGIN CERTIFICATE-----' "$ca"
if grep -q 'PRIVATE KEY' "$ca"; then exit 1; fi
# Use target headers for libjpeg 9. The camera loads libjpeg.so.9 only for local preview.
set --
if [ -n "${JPEG_INCLUDE_DIR:-}" ]; then
    set -- -I "$JPEG_INCLUDE_DIR" -I "${JPEG_CONFIG_DIR:-$JPEG_INCLUDE_DIR/riscv64-linux-gnu}"
fi
"$cc" "$@" -x c -fsyntax-only - <<'EOF'
#include <stddef.h>
#include <stdio.h>
#include <jpeglib.h>
#if JPEG_LIB_VERSION != 90
#error The K230D factory image requires libjpeg 9 headers
#endif
EOF
mkdir -p "$out"
"$cc" -std=gnu11 -O2 -Wall -Wextra -Werror -s "$here/k230d_live_audio.c" \
    -o "$out/k230d-live-audio" -ldl
"$cc" "$@" -std=gnu11 -O2 -Wall -Wextra -Werror -s "$here/k230d_live_camera.c" \
    -o "$out/k230d-live-camera" -ldl
install -m 0644 "$ca" "$out/moss-ca.pem"
