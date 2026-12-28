#!/bin/bash
# Architecture-independent source installer, using the target system's Python.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist
tar --exclude='__pycache__' --exclude='*.pyc' --exclude='native/prebuilt' \
    --transform='s,^,multiseat/,' -czf dist/multiseat-linux-source.tar.gz \
    LICENSE README.md multiseat multiseat_gui.py multiseat_main.py \
    install.sh install-daemon.sh uninstall.sh multiseat.patch drm-lease-manager.patch \
    packaging/platform.sh packaging/fetch-sources.sh packaging/sources.lock packaging/vendor \
    build-stack.sh native shared
