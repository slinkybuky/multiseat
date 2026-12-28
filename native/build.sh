#!/bin/bash
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
dest=$1
source "$src/detect.sh"
detect_kwin "$src" || { echo "Unsupported KWin build" >&2; exit 1; }
fingerprint=$(cd "$src" && sha256sum build.sh patch.py lease.inc detect.sh versions | sha256sum)
valid_build() {
    [[ -f $1/source.sha256 && $(cat "$1/source.sha256") == "$fingerprint" ]] &&
        sha256sum --status -c "$1/stock.sha256" &&
        [[ -f $1/bin/kwin_wayland && -f $1/bin/libkwin.so.6 ]]
}
stage() {
    mkdir -p "$dest/bin" "$dest/launcher"
    install -m755 "$src/kwin_wayland" "$dest/launcher/"
    install -m644 "$src/launcher.env" "$dest/"
    install -m755 "$1/kwin_wayland" "$1/libkwin.so.6" "$dest/bin"
    install -m755 "$src/session" "$src/broker" "$dest/"
    sha256sum /usr/bin/kwin_wayland "$stock_lib" >"$dest/stock.sha256"
    echo "$fingerprint" >"$dest/source.sha256"
    ldd "$dest/bin/kwin_wayland" | grep -F "libkwin.so.6 => $dest/bin/libkwin.so.6 "
    "$dest/bin/kwin_wayland" --version
}
for cache in /opt/multiseat/native "$src/prebuilt"; do
    if valid_build "$cache"; then
        echo "Reusing matching private KWin build"
        stage "$cache/bin"
        exit 0
    fi
done
work=$(mktemp -d /var/tmp/multiseat-kwin.XXXXXXXX)
trap 'rm -rf "$work"' EXIT
cd "$work"
curl -fLsS --retry 3 https://codeload.github.com/KDE/kwin/tar.gz/refs/tags/v$version -o source.tar.gz
echo "$checksum  source.tar.gz" | sha256sum -c -
tar xzf source.tar.gz --no-same-owner
cd "kwin-$version"
/usr/bin/python3 "$src/patch.py"
cmake -S . -B build -G Ninja -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_BUILD_RPATH_USE_ORIGIN=ON \
    -DCMAKE_CXX_FLAGS_RELEASE="-O1 -DNDEBUG"
# Allow at least 3 GiB per compilation job on smaller machines.
jobs=$(awk '/MemAvailable:/ {print int($2 / 3145728)}' /proc/meminfo)
jobs=$(( jobs < 1 ? 1 : jobs > 8 ? 8 : jobs ))
cmake --build build --parallel "$jobs" --target kwin_wayland
stage build/bin
