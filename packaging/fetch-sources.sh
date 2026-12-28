#!/bin/bash
# Download the locked commits into build/sources.tar.gz
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -f packaging/sources.lock ]] || bash packaging/lock.sh
mkdir -p build; D=$(mktemp -d); trap 'rm -rf "$D"' EXIT
while read -r name url sha; do
  archive="packaging/vendor/$name-$sha.tar.gz"
  if [[ $name == drm-lease-manager && -f $archive ]]; then
    # The archive includes the top-level source directory and license.
    grep -F "  $archive" packaging/vendor/SHA256SUMS | sha256sum --check --strict -
    tar -xzf "$archive" -C "$D"
    test -s "$D/$name/meson.build"
    continue
  fi
  for attempt in 1 2 3; do
    if git clone -q "$url" "$D/$name"; then break; fi
    if (( attempt == 3 )); then exit 1; fi
    rm -rf "$D/$name"
    sleep "$((attempt * 5))"
  done
  git -C "$D/$name" checkout -q "$sha"
  rm -rf "$D/$name/.git"
done < packaging/sources.lock
cp packaging/sources.lock "$D/"
tar -C "$D" -czf build/sources.tar.gz .
