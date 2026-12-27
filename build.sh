#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")" && pwd)
container=${EASYDUCK_BUILD_CONTAINER:-easyduck-robot-sdk-build-20261103}
cache=${EASYDUCK_CARGO_CACHE:-/tmp/easyduck-target-20261123-64d7744}
cargo=${EASYDUCK_CARGO:-/root/.cargo/bin/cargo}
host=${1:-arm64}
case "$host" in
    arm64|native) ;;
    *) printf 'Usage: bash build.sh [arm64|native]\n' >&2; exit 2 ;;
esac
output=$root/build/$host
mkdir -p "$output/bin" "$output/logs"
stage=$(docker exec "$container" mktemp -d /tmp/domi-walk.XXXXXXXX)
case "$stage" in
    /tmp/domi-walk.*) ;;
    *) printf 'Unexpected build directory from container\n' >&2; exit 1 ;;
esac
trap 'docker exec "$container" rm -rf -- "$stage" >/dev/null 2>&1 || true' EXIT
tar -C "$root/runtime" --exclude=target --exclude=.git -cf - . |
    docker exec -i "$container" tar -xf - -C "$stage"

parameters=(--locked --offline --release -p robotd --bin robotd --bin domi-walk-replay)
environment=(-e "CARGO_TARGET_DIR=$cache")
binary_dir=$cache/release
if [[ "$host" == arm64 ]]; then
    target=aarch64-unknown-linux-gnu
    linker=${EASYDUCK_CROSS_CC:-aarch64-linux-gnu-gcc}
    sysroot=${EASYDUCK_SYSROOT:-/opt/gst-sysroot}
    parameters+=(--target "$target")
    binary_dir=$cache/$target/release
    environment+=(-e "CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=$linker"
        -e "CC_aarch64_unknown_linux_gnu=$linker" -e PKG_CONFIG_ALLOW_CROSS=1
        -e "PKG_CONFIG_SYSROOT_DIR=$sysroot" -e "PKG_CONFIG_PATH=$sysroot/usr/lib/aarch64-linux-gnu/pkgconfig")
fi
docker exec -w "$stage" "${environment[@]}" "$container" "$cargo" build "${parameters[@]}" \
    2>&1 | tee "$output/logs/build.log"
for binary in robotd domi-walk-replay; do
    docker cp "$container:$binary_dir/$binary" "$output/bin/$binary"
done
(cd "$output" && sha256sum bin/robotd bin/domi-walk-replay > SHA256SUMS)
file "$output/bin/robotd" "$output/bin/domi-walk-replay"
