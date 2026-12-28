# Shared by the checkout and standalone installers. A pre-provisioned
# systemd host does not need one of the package managers listed here.
platform_manager() {
    local cmd ID="" ID_LIKE="" distro
    if [[ -r ${1:-/etc/os-release} ]]; then
        source "${1:-/etc/os-release}"
        for distro in "$ID" $ID_LIKE; do
            case "$distro" in
                arch|manjaro|cachyos|endeavouros) cmd=pacman ;;
                debian|ubuntu|linuxmint|pop) cmd=apt-get ;;
                fedora|rhel|centos|rocky|almalinux) cmd=dnf ;;
                opensuse*|suse|sles) cmd=zypper ;;
                *) continue ;;
            esac
            if command -v "$cmd" >/dev/null; then echo "$cmd"; return; fi
        done
    fi
    for cmd in apt-get dnf zypper pacman; do
        if command -v "$cmd" >/dev/null; then echo "$cmd"; return; fi
    done
    echo system
}

guest_launcher() {
    local cmd
    for cmd in startplasma-wayland gnome-session Hyprland niri weston labwc sway; do
        command -v "$cmd" >/dev/null && return 0
    done
    return 1
}

install_portable_deps() {
    local -a extra=()
    guest_launcher || extra+=(weston)
    case "$1" in
        apt-get)
            [[ -f $SRC/app.tar.gz ]] || extra+=(python3-pyqt6)
            apt-get install -y python3 sudo acl dbus-user-session libpam-systemd "${extra[@]}" ;;
        dnf)
            [[ -f $SRC/app.tar.gz ]] || extra+=(python3-qt6)
            dnf install -y python3 sudo acl systemd-pam "${extra[@]}" ;;
        zypper)
            [[ -f $SRC/app.tar.gz ]] || extra+=(python3-PyQt6)
            zypper --non-interactive install python3 sudo acl "${extra[@]}" ;;
    esac
}

check_portable_deps() {
    local cmd
    local -a missing=()
    for cmd in loginctl systemctl systemd-run udevadm setfacl useradd userdel groupadd usermod \
               runuser dbus-update-activation-environment sudo visudo; do
        command -v "$cmd" >/dev/null || missing+=("$cmd")
    done
    [[ -f /etc/pam.d/login || -f /usr/lib/pam.d/login ]] || missing+=("PAM login")
    /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null || missing+=("Python 3.10+")
    if [[ ! -f $SRC/app.tar.gz ]]; then
        /usr/bin/python3 -I -c 'import PyQt6.QtWidgets' 2>/dev/null || missing+=(PyQt6)
    fi
    guest_launcher || missing+=("a guest compositor such as weston")
    if (( ${#missing[@]} )); then
        printf 'Missing runtime requirements: %s\n' "${missing[*]}" >&2
        return 1
    fi
}
