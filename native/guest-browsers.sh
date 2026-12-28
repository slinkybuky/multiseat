# Sourced by the leased Plasma guest before startplasma imports its environment.
# Prefer Xwayland for Chromium windows on NVIDIA. Preserve desktop actions,
# profile selection and URL arguments. Never edit a user's browser profile.
guest_browsers() {
    local driver=$1 data=${XDG_DATA_DIRS:-/usr/local/share:/usr/share}
    local layer source dir name
    local -a dirs
    [[ $driver == nvidia && ${MULTISEAT_BROWSER_BACKEND:-auto} != wayland ]] || return 0
    command -v Xwayland >/dev/null || return 0
    layer=$(mktemp -d "$XDG_RUNTIME_DIR/multiseat-browsers.XXXXXXXX") || return 0
    mkdir "$layer/applications" || return 0
    IFS=: read -ra dirs <<< "$data"
    for name in google-chrome google-chrome-stable opera-gx; do
        for dir in "${dirs[@]}"; do
            source=$dir/applications/$name.desktop
            [[ $dir == /* && -f $source && -r $source ]] || continue
            # Skip custom commands, Flatpak launchers and explicit user flags.
            if ! grep -q -- '--ozone-platform' "$source"; then
                sed -E 's#^(Exec=([^[:space:]]*/)?(google-chrome(-stable)?|opera-gx))([[:space:]]|$)#\1 --ozone-platform=x11\5#' \
                    "$source" > "$layer/applications/$name.desktop" || rm -f "$layer/applications/$name.desktop"
            fi
            break
        done
    done
    export XDG_DATA_DIRS="$layer:$data"
}
