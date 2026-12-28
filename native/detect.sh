# Source this file from the installer and the private KWin builder.
detect_kwin() {
    local root=$1 path
    [[ -x /usr/bin/startplasma-wayland && -x /usr/bin/kwin_wayland_wrapper ]] || return 1
    # This integration relies on Plasma starting the normal KWin wrapper.
    local unit
    unit=$(find /usr/lib/systemd/user /usr/share/systemd/user /lib/systemd/user /usr/lib64/systemd/user \
        -name plasma-kwin_wayland.service -print -quit 2>/dev/null || :)
    [[ -n $unit ]] && grep -Eq '^ExecStart=(/usr/bin/)?kwin_wayland_wrapper([[:space:]]|$)' "$unit" || return 1
    path=$(ldd /usr/bin/kwin_wayland | awk '$1 == "libkwin.so.6" {print $3}') || return 1
    [[ $path == /usr/lib* && -f $path ]] || return 1
    stock_lib=$path
    version=$(basename "$(readlink -f "$path")")
    version=${version#libkwin.so.}
    checksum=$(awk -v v="$version" '$1 == v {print $2}' "$root/versions")
    [[ $checksum =~ ^[0-9a-f]{64}$ ]]
}
