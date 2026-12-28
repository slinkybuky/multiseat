#!/bin/bash
# One-time install (Arch/CachyOS):  sudo ./install.sh [--no-snapshot]
set -euo pipefail
SRC=$(cd "$(dirname "$0")" && pwd); OPT=/opt/multiseat; STACK=$OPT/stack
die() { echo "ERROR: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run with sudo"
USER_=${SUDO_USER:-}; [[ -n $USER_ || -z ${PKEXEC_UID:-} ]] || USER_=$(id -nu "$PKEXEC_UID")
AUTO=0; SNAPSHOT=1
for arg in "$@"; do
  case "$arg" in
    --automatic) AUTO=1 ;;
    --no-snapshot) SNAPSHOT=0 ;;
    *) die "unknown option $arg" ;;
  esac
done
if (( AUTO )); then
  [[ -f /var/lib/multiseat/install/standalone ]] || die "not a standalone installation"
else
  [[ -n $USER_ && $USER_ != root ]] || die "run via sudo from your normal account"
fi
command -v pacman >/dev/null || die "only Arch-based systems are supported"
[[ -f $SRC/multiseat.patch ]] || die "multiseat.patch is missing"
exec > >(tee -a /var/log/multiseat-install.log) 2>&1

snapshot() {
  local d="before multiseat $(date +%F_%H%M%S)"
  if command -v snapper >/dev/null && snapper -c root create -d "$d"; then echo "snapper snapshot: $d"
  elif command -v timeshift >/dev/null && timeshift --create --scripted --comments "$d"; then echo "timeshift snapshot: $d"
  elif [[ $(findmnt -no FSTYPE /) == btrfs ]] && btrfs subvolume snapshot -r / "/.multiseat-snapshot-$(date +%s)"; then
    echo "btrfs snapshot of / created (other subvolumes are not included)"
  else die "no snapshot could be made. Set up snapper or timeshift, or pass --no-snapshot"; fi
}
echo "::step 1 Taking a system snapshot"
(( SNAPSHOT == 0 )) || snapshot
echo "::step 2 Installing packages"

# remember what existed, so uninstall.sh removes only what was added here
REC=/var/lib/multiseat/install; mkdir -p $REC
[[ -f $REC/udev-before ]] || ls /etc/udev/rules.d/72-seat-* > $REC/udev-before 2>/dev/null || true
before=$(mktemp); pacman -Qq | sort > "$before"
pacman -S --needed --noconfirm base-devel git meson ninja cmake pkgconf python python-pyqt6 sudo acl \
  weston labwc libdrm libinput wayland wayland-protocols libxkbcommon pixman seatd hwdata \
  libdisplay-info libliftoff mesa libxml2 cairo pango glib2 librsvg libpng xorg-xwayland \
  xcb-util-wm xcb-util-renderutil xcb-util-cursor pipewire pipewire-pulse wireplumber bluez-utils \
  || die "package install failed; update the system (pacman -Syu) and run again"
pacman -Qq | sort | comm -13 "$before" - >> $REC/packages; sort -u -o $REC/packages $REC/packages; rm -f "$before"

echo "::step 3 Setting up the compositor (compiling it can take several minutes)"
# The patched stack lives in a private prefix; releases ship it prebuilt
OK=
mkdir -p $OPT; rm -rf $STACK.old; [[ -d $STACK ]] && mv $STACK $STACK.old
cleanup() {
  [[ $OK ]] && return
  rm -rf $STACK; [[ -d $STACK.old ]] && mv $STACK.old $STACK
  echo "Install failed; previous build restored. Log: /var/log/multiseat-install.log" >&2
}
trap cleanup EXIT
matches() {  # does the stack run against this system's libraries?
  for f in $STACK/bin/multiseat-display $STACK/bin/labwc $STACK/bin/drm-lease-manager; do
    [[ -x $f ]] && ! ldd $f | grep -q "not found" || return 1
  done
}
[[ -f $SRC/stack.tar.gz ]] && tar -C $OPT -xzf "$SRC/stack.tar.gz" --no-same-owner
if ! matches; then
  echo "compiling this version's bundled sources for your system"
  rm -rf $STACK; bash "$SRC/build-stack.sh"
  matches || die "the build does not run on this system"
fi
OK=1; rm -rf $STACK.old

echo "::step 4 Configuring accounts"
# throwaway accounts may run sudo, but only with the ROOT password
groupadd -rf multiseat-guests; groupadd -rf multiseat
printf 'Defaults:%%multiseat-guests rootpw\n%%multiseat-guests ALL=(ALL:ALL) ALL\n' > /etc/sudoers.d/.ms
visudo -cf /etc/sudoers.d/.ms && chmod 440 /etc/sudoers.d/.ms && mv /etc/sudoers.d/.ms /etc/sudoers.d/90-multiseat-guests

echo "::step 5 Installing the manager and its service"
if (( AUTO )); then
  bash "$SRC/install-daemon.sh"
else
  bash "$SRC/install-daemon.sh" "$USER_"
fi
cp "$SRC/multiseat.patch" "$SRC/uninstall.sh" $OPT/
cat > /etc/xdg/autostart/multiseat-confirm.desktop <<UNIT
[Desktop Entry]
Type=Application
Name=Multiseat confirmation
Exec=$([[ -f $SRC/app.tar.gz ]] && echo "$OPT/app/multiseat/multiseat gui" || echo "python3 $OPT/multiseat_gui.py") --confirm-only
UNIT
passwd -S root | grep -q ' P ' || echo "NOTE: root has no password, so guest sudo will always fail. Set one with: sudo passwd root"
if [[ -f $SRC/app.tar.gz ]]; then
  touch "$REC/standalone"
  cat > /etc/systemd/system/multiseat-update.service <<'UNIT'
[Unit]
Description=Install stable Multiseat updates while seats are idle
Wants=network-online.target
After=network-online.target
ConditionPathExists=/var/lib/multiseat/install/standalone
[Service]
Type=oneshot
ExecStart=/opt/multiseat/app/multiseat/multiseat update --automatic
TimeoutStartSec=infinity
UNIT
  cat > /etc/systemd/system/multiseat-update.timer <<'UNIT'
[Unit]
Description=Check for Multiseat updates
[Timer]
OnBootSec=10min
OnCalendar=*-*-* 00,06,12,18:00:00
Persistent=true
RandomizedDelaySec=5min
[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload
  # Preserve the system-wide choice made in the manager.
  if systemctl is-enabled --quiet multiseat-update.timer; then
    systemctl start multiseat-update.timer
  fi
fi
echo "Installed."
