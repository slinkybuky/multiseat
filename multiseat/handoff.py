"""Start a compositor only after its own logind session has the extra seat."""
import re
import subprocess
import time
from pathlib import Path


# Runs as the seat user, inside the service's PAM session. Keep the script
# constant and pass the compositor and its arguments as separate argv items.
GUEST_PATHS = r'''
export XDG_CONFIG_HOME="$HOME/.config" XDG_DATA_HOME="$HOME/.local/share"
export XDG_CACHE_HOME="$HOME/.cache" XDG_STATE_HOME="$HOME/.local/state"
export TMPDIR="$XDG_RUNTIME_DIR/multiseat-tmp"
mkdir -p -m 700 "$TMPDIR" || exit 1
'''

ACTIVATE = (r'''
set -eu
fail() { echo "seat startup: $*" >&2; exit 1; }
sid=${XDG_SESSION_ID:-self}
actual=$(loginctl show-session "$sid" -p Seat --value) || fail "no logind session for $XDG_SEAT"
[ "$actual" = "$XDG_SEAT" ] || fail "expected $XDG_SEAT, got ${actual:-no seat}"
[ "$actual" != seat0 ] || fail "refusing to switch the main seat"
active() { [ "$(loginctl show-session "$sid" -p Active --value)" = yes ]; }
if ! active; then
    current=$(loginctl show-seat "$actual" -p ActiveSession --value) || fail "cannot inspect $actual"
    if [ -n "$current" ]; then
        class=$(loginctl show-session "$current" -p Class --value) || fail "cannot inspect session $current"
        [ "$class" = greeter ] || fail "$actual already has an active $class session ($current)"
    fi
    loginctl activate "$sid" || fail "logind could not activate $actual"
    i=0
    until active; do
        i=$((i+1))
        [ "$i" -lt 30 ] || fail "timed out waiting for $actual to become active"
        sleep 0.1
    done
fi

# Give D-Bus activated desktop services the same seat, DRM device and
# guest policy as the launcher. The user manager predates the PAM session.
if [ -n "${MULTISEAT_GUEST_DESKTOP:-}" ]; then
    cd "$HOME" || fail "cannot enter guest home"
    export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    i=0
    until [ -S "$XDG_RUNTIME_DIR/bus" ]; do
        i=$((i+1))
        [ "$i" -lt 50 ] || fail "guest session bus unavailable"
        sleep 0.1
    done
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
''' + GUEST_PATHS + r'''
    dbus-update-activation-environment --systemd XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME TMPDIR \
        XDG_SEAT XDG_SESSION_ID \
        XDG_SESSION_TYPE XDG_CURRENT_DESKTOP XDG_SESSION_DESKTOP DESKTOP_SESSION \
        XDG_CONFIG_DIRS MULTISEAT_SEAT KWIN_DRM_DEVICES AQ_DRM_DEVICES \
        __EGL_VENDOR_LIBRARY_FILENAMES GBM_BACKEND || fail "cannot set guest desktop environment"
    if [ "$MULTISEAT_GUEST_DESKTOP" = gnome ]; then
        for key in disable-log-out disable-user-switching disable-lock-screen; do
            gsettings set org.gnome.desktop.lockdown "$key" true || fail "cannot set $key"
        done
    fi
fi
exec "$@"
''').strip()


def master(card):
    """Best-effort read of the kernel's DRM client table, when mounted."""
    if not re.fullmatch(r"card[0-9]+", card):
        return ""
    try:
        rows = Path(f"/sys/kernel/debug/dri/{card[4:]}/clients").read_text().splitlines()
    except OSError:
        return ""
    for row in rows[1:]:
        match = re.search(r"^\s*(.+?)\s+(\d+)\s+\d+\s+y\s", row)
        if match:
            return f"{match[1]} (pid {match[2]})"
    return ""


def wait_release(cards):
    """udevadm settle drains udev workers, but not desktop event queues."""
    if not cards:
        return
    deadline = time.monotonic() + 2
    time.sleep(0.25)
    while any(master(card) for card in cards) and time.monotonic() < deadline:
        time.sleep(0.1)


def failure(seat, since):
    """PAM can put compositor output in session-N.scope instead of its unit."""
    try:
        lines = subprocess.check_output(
            ["journalctl", "-b", "--no-pager", "-o", "cat", "-n", "120",
             "--since", f"@{int(since)}", "-t", seat.unit],
            text=True, errors="replace", timeout=3).splitlines()
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in reversed(lines):
        if "seat startup:" in line:
            return line.strip()[:300]
        if "Device or resource busy" in line:
            holder = master(seat.card)
            detail = f" DRM master: {holder}." if holder else ""
            return f"{seat.card} is busy. Logind could not give it to {seat.seat_id}.{detail} Another session may still control the GPU."
        if "Failed to import dmabuf" in line:
            return f"Graphics buffer import failed on {seat.card}. Check the EGL driver."
    return next((line.strip()[:300] for line in reversed(lines)
                 if any(word in line.lower() for word in ("error:", "fatal:", "permission denied"))), "")


# Apps share the compositor account's runtime directory. A separate PAM
# login for each app would compete for the same foreground seat.
FIND_DISPLAY = r'''
# Read only display metadata, never eval a user manager's environment.
unset DISPLAY XAUTHORITY WAYLAND_DISPLAY WAYLAND_SOCKET
session_env=$(systemctl --user show-environment 2>/dev/null || :)
while IFS= read -r entry; do
    case "$entry" in
        DISPLAY=*|XAUTHORITY=*|XDG_CURRENT_DESKTOP=*|XDG_SESSION_DESKTOP=*)
            export "$entry" ;;
        WAYLAND_DISPLAY=wayland-*)
            if [ -S "$XDG_RUNTIME_DIR/${entry#*=}" ]; then export "$entry"; fi ;;
    esac
done <<EOF
$session_env
EOF
if [ -z "${WAYLAND_DISPLAY:-}" ]; then
    for socket in "$XDG_RUNTIME_DIR"/wayland-*; do
        if [ -S "$socket" ]; then
            export WAYLAND_DISPLAY="${socket##*/}"
            break
        fi
    done
fi
'''.strip()

WAIT_FOR_DISPLAY = (r'''
set -eu
cd "$HOME"
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
''' + GUEST_PATHS + r'''
i=0
while :; do
''' + FIND_DISPLAY + r'''
    if [ -n "${WAYLAND_DISPLAY:-}" ]; then
        # Give Plasma time to publish Xwayland credentials after binding.
        if [ "${XDG_CURRENT_DESKTOP:-}" != KDE ] || [ -n "${DISPLAY:-}" ] || [ "$i" -ge 50 ]; then
            break
        fi
    fi
    i=$((i+1))
    [ "$i" -lt 250 ] || { echo "No guest Wayland socket" >&2; exit 1; }
    sleep 0.1
done
exec "$@"
''').strip()
