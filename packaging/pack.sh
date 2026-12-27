#!/bin/bash
# Generate AUR metadata for the standalone installer: pack.sh VERSION REPO
set -euo pipefail
cd "$(dirname "$0")/.."; V=$1; REPO=$2
cp packaging/multiseat.install dist/
sed -e "s|@VERSION@|$V|" -e "s|@REPO@|$REPO|g" -e "s|@SHA@|$(sha256sum dist/multiseat-setup | cut -d' ' -f1)|" \
  packaging/PKGBUILD.in > dist/PKGBUILD
