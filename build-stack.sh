#!/bin/bash
# Compile the bundled sources into /opt/multiseat/stack
set -euo pipefail
SRC=$(cd "$(dirname "$0")" && pwd); STACK=/opt/multiseat/stack
die() { echo "ERROR: $*" >&2; exit 1; }
TAR=$SRC/sources.tar.gz; [[ -f $TAR ]] || TAR=$SRC/build/sources.tar.gz
[[ -f $TAR ]] || die "sources.tar.gz is missing"
WORK=$(mktemp -d /var/tmp/multiseat.XXXXXX); trap 'rm -rf "$WORK"' EXIT
export PKG_CONFIG_PATH=$STACK/lib/pkgconfig LDFLAGS="-Wl,-rpath,$STACK/lib" CPATH=$STACK/include LIBRARY_PATH=$STACK/lib
mkdir -p $STACK
mkdir -p "$STACK/bin"
bash "$SRC/shared/build.sh" "$STACK/bin/multiseat-display"
tar -C "$WORK" -xzf "$TAR"
cd "$WORK"
make -C tomlc99 install prefix=$STACK
mkdir -p $STACK/lib/pkgconfig  # tomlc99 ships no .pc file, which meson needs
printf 'Name: libtoml
Description: TOML parser
Version: 1.0
Cflags: -I%s/include
Libs: -L%s/lib -ltoml
' "$STACK" "$STACK" > $STACK/lib/pkgconfig/libtoml.pc
git -C drm-lease-manager apply "$SRC/drm-lease-manager.patch"
meson setup drm-lease-manager/build drm-lease-manager --prefix=$STACK --libdir=lib
ninja -C drm-lease-manager/build install
mkdir -p labwc/subprojects && rm -rf labwc/subprojects/wlroots && mv wlroots labwc/subprojects/wlroots
git -C labwc/subprojects/wlroots apply --check "$SRC/multiseat.patch" || die "the lease patch does not fit these wlroots sources"
git -C labwc/subprojects/wlroots apply "$SRC/multiseat.patch"
meson setup labwc/build labwc --prefix=$STACK --libdir=lib --force-fallback-for=wlroots-0.20 -Dwerror=false -Dwlroots:werror=false
ninja -C labwc/build install
ldd $STACK/bin/labwc | grep -q libdlmclient || ldd $STACK/lib/libwlroots* | grep -q libdlmclient \
  || die "labwc was built without lease support"
