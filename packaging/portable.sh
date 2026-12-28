#!/bin/bash
# Architecture-independent source installer, using the target system's Python.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist
tar --exclude='__pycache__' --exclude='*.pyc' --exclude='native/prebuilt' \
    --transform='s,^,multiseat/,' -czf dist/multiseat-linux-source.tar.gz \
    LICENSE README.md multiseat multiseat_gui.py multiseat_main.py \
    install.sh install-daemon.sh uninstall.sh packaging/platform.sh native
# One file for systems that cannot run the compiled x86-64 installer.
out=dist/multiseat-linux.sh
cat >"$out" <<'SETUP'
#!/bin/bash
set -euo pipefail
if [[ ${1:-} != --check && $EUID != 0 ]]; then
    exec sudo /bin/bash "$0" "$@"
fi
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
line=$(awk '/^__MULTISEAT_ARCHIVE__$/ {print NR + 1; exit}' "$0")
tail -n +"$line" "$0" | tar -xz --no-same-owner -C "$work"
bash "$work/multiseat/install.sh" "$@"
exit 0
__MULTISEAT_ARCHIVE__
SETUP
cat dist/multiseat-linux-source.tar.gz >>"$out"
chmod 755 "$out"
