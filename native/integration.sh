# Manage only our own override. The optional EnvironmentFile also makes
# cached units use stock KWin immediately after the integration is removed.
plasma_integration() {
    local root=$1 operation=$2 src=$3
    local dir="$root/etc/systemd/user/plasma-kwin_wayland.service.d"
    local file="$dir/90-multiseat.conf"
    local old="$root/usr/share/wayland-sessions/plasma-multiseat.desktop"
    if [[ -e $file ]] && ! grep -qxF '# Managed by Multiseat. KDE still starts its own kwin_wayland_wrapper.' "$file"; then
        echo "Preserving unrelated override at $file" >&2
        return 1
    fi
    if [[ $operation == enable ]]; then
        install -Dm644 "$src/90-multiseat.conf" "$file" || return 1
    else
        rm -f "$file"
        rmdir "$dir" 2>/dev/null || :
    fi
    if [[ -f $old ]] && grep -qF '/opt/multiseat/native/session' "$old"; then
        rm -f "$old"
    fi
}

# An update may never silently convert an integrated desktop to dedicated-only.
can_replace_integration() {
    local opt=$1 dedicated=$2
    [[ $dedicated == 1 || ( ! -f $opt/native/launcher.env && ! -x $opt/native/bin/kwin_wayland ) ]]
}
