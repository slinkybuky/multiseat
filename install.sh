#!/bin/bash
# One-time install (systemd Linux):  sudo ./install.sh [--no-snapshot]
set -euo pipefail
SRC=$(cd "$(dirname "$0")" && pwd); OPT=/opt/multiseat; STACK=$OPT/stack
die() { echo "ERROR: $*" >&2; exit 1; }
source "$SRC/packaging/platform.sh"
source "$SRC/native/detect.sh"
manager=$(platform_manager)
if [[ ${1:-} == --check ]]; then
  echo "Package manager: $manager"
  if detect_kwin "$SRC/native"; then
    echo "Native Plasma build candidate: KWin $version (requires matching development packages)"
  else
    echo "Native Plasma sharing unavailable. Dedicated GPUs can still be used."
  fi
  [[ -d /run/systemd/system ]] && loginctl list-seats --no-legend >/dev/null ||
    die "This backend needs running systemd, logind and udev."
  check_portable_deps || exit 1
  echo "Dedicated GPU runtime prerequisites found."
  exit 0
fi
[[ $EUID -eq 0 ]] || die "run with sudo"
USER_=${SUDO_USER:-}; [[ -n $USER_ || -z ${PKEXEC_UID:-} ]] || USER_=$(id -nu "$PKEXEC_UID")
AUTO=0; SNAPSHOT=1; DEDICATED=0; PREPARED=0
for arg in "$@"; do
  case "$arg" in
    --dedicated-only) DEDICATED=1 ;;
    --no-packages) PREPARED=1 ;;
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
[[ -d /run/systemd/system ]] && loginctl list-seats --no-legend >/dev/null ||
    die "This backend needs running systemd, logind and udev."
[[ -w /usr/share && -w /etc ]] || die "This installer requires writable /usr/share and /etc."
if (( AUTO )); then
  [[ ! -f /var/lib/multiseat/install/dedicated ]] || DEDICATED=1
  [[ ! -f /var/lib/multiseat/install/prepared ]] || PREPARED=1
fi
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
native=()
if (( ! DEDICATED )) && detect_kwin "$SRC/native"; then
  native=(extra-cmake-modules plasma-wayland-protocols vulkan-headers curl)
fi
if (( ! PREPARED )); then
  if [[ $manager == pacman ]]; then
    before=$(mktemp); pacman -Qq | sort > "$before"
    if (( DEDICATED )); then
      pacman -S --needed --noconfirm python python-pyqt6 sudo acl weston xorg-xwayland
    else
      pacman -S --needed --noconfirm "${native[@]}" base-devel git meson ninja cmake pkgconf python python-pyqt6 sudo acl \
      weston labwc libdrm libinput wayland wayland-protocols libxkbcommon pixman seatd hwdata \
      libdisplay-info libliftoff mesa libxml2 cairo pango glib2 librsvg libpng xorg-xwayland \
      xcb-util-wm xcb-util-renderutil xcb-util-cursor pipewire pipewire-pulse wireplumber bluez-utils \
      || die "package install failed; update the system (pacman -Syu) and run again"
    fi
    pacman -Qq | sort | comm -13 "$before" - >> $REC/packages; sort -u -o $REC/packages $REC/packages; rm -f "$before"

  else
    install_portable_deps "$manager"
  fi
fi
check_portable_deps || die "Install the listed prerequisites and retry."
mkdir -p /usr/local/bin /usr/share/applications /etc/xdg/autostart /etc/sudoers.d

echo "::step 3 Setting up the compositor (compiling it can take several minutes)"
# The patched stack lives in a private prefix; releases ship it prebuilt
mkdir -p "$OPT"
if [[ $manager == pacman ]] && (( ! PREPARED && ! DEDICATED )); then
  OK=
  rm -rf $STACK.old; [[ -d $STACK ]] && mv $STACK $STACK.old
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
    if [[ ! -f $SRC/sources.tar.gz && ! -f $SRC/build/sources.tar.gz ]]; then
      bash "$SRC/packaging/fetch-sources.sh"
    fi
    rm -rf $STACK; bash "$SRC/build-stack.sh"
    matches || die "the build does not run on this system"
  fi
else
  echo "Using distribution compositors for dedicated GPU seats."
fi
if (( ${#native[@]} )); then
  echo "Building the private Plasma (Multiseat) session for KWin $version"
  rm -rf "$OPT/native.new"
  if bash "$SRC/native/build.sh" "$OPT/native.new"; then
    if [[ -d $OPT/native ]] && diff -qr "$OPT/native" "$OPT/native.new" >/dev/null; then
      rm -rf "$OPT/native.new"
    else
      rm -rf "$OPT/native.old"
      if [[ -d $OPT/native ]]; then mv "$OPT/native" "$OPT/native.old"; fi
      mv "$OPT/native.new" "$OPT/native"
    fi
    install -Dm644 "$SRC/native/plasma-multiseat.desktop" /usr/share/wayland-sessions/plasma-multiseat.desktop
    rm -rf "$OPT/native.old"
    echo "Log in to Plasma (Multiseat) for native GPU sharing."
  else
    rm -rf "$OPT/native.new"
    if [[ $manager == pacman ]]; then
      die "Private KWin build failed. Stock Plasma is unchanged."
    fi
    echo "WARNING: Native sharing unavailable. Install KWin build dependencies and reinstall for sharing."

  fi
fi
if [[ $manager == pacman ]] && (( ! PREPARED && ! DEDICATED )); then
  OK=1; rm -rf $STACK.old
fi
if (( DEDICATED )); then touch "$REC/dedicated"; else rm -f "$REC/dedicated"; fi
if (( PREPARED )); then touch "$REC/prepared"; else rm -f "$REC/prepared"; fi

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
