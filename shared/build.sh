#!/bin/bash
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
output=$(realpath -m "$1")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
xml=$(pkg-config --variable=pkgdatadir wayland-protocols)
for name in ext-foreign-toplevel-list ext-image-capture-source ext-image-copy-capture viewporter xdg-shell layer; do
  file=$xml/staging/$name/$name-v1.xml
  if [[ $name == viewporter ]]; then file=$xml/stable/viewporter/viewporter.xml; fi
  if [[ $name == xdg-shell ]]; then file=$xml/stable/xdg-shell/xdg-shell.xml; fi
  if [[ $name == layer ]]; then file=$src/layer.xml; fi
  wayland-scanner client-header "$file" "$name.h"
  wayland-scanner private-code "$file" "$name.c"
done
cc -O2 -Wall -Wextra -Wno-unused-parameter -I. "$src/display.c" ./*.c -o "$output" $(pkg-config --cflags --libs wayland-client libsystemd)
