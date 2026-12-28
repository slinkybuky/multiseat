"""Trusted Wayland launchers. A session name from logind is never a command."""
import re

# key -> executable and arguments, XDG desktop name, process holding the GPU
DESKTOPS = {
    "plasma": (("startplasma-wayland",), "KDE", "kwin_wayland"),
    "gnome": (("gnome-session", "--session=gnome"), "GNOME", "gnome-shell"),
    "hyprland": (("Hyprland",), "Hyprland", "Hyprland"),
    "niri": (("niri", "--session"), "niri", "niri"),
}
BASIC = ("labwc", "sway", "weston", "cage")
ALIASES = {"plasma-multiseat": "plasma", "kde": "plasma", "kde-plasma": "plasma", "plasmawayland": "plasma",
           "plasma-wayland": "plasma", "gnome-wayland": "gnome"}
GUEST_CONFIG = "/run/multiseat/guest-config"
PLASMA_POLICY = {
    "kdeglobals": (
        "[KDE Action Restrictions][$i]\n"
        "logout=false\naction/switch_user=false\naction/start_new_session=false\n"
        "action/lock_screen=false\n"
    ),
    "kscreenlockerrc": "[Daemon][$i]\nAutolock=false\nLockOnResume=false\n",
}


def desktop_key(value):
    for part in re.split("[:;]", str(value).casefold()):
        key = ALIASES.get(part, part)
        if key in BASIC or key in DESKTOPS:
            return key
    return ""


def main_desktop(run):
    """Ask logind about seat0 even if the manager was opened on another seat."""
    sid = run(["loginctl", "show-seat", "seat0", "-p", "ActiveSession", "--value"]).strip()
    if not re.fullmatch(r"[a-zA-Z0-9_]+", sid):
        return ""
    name = run(["loginctl", "show-session", sid, "-p", "Desktop", "--value"]).strip()
    return name if re.fullmatch(r"[a-zA-Z0-9_.:;-]+", name) else ""
