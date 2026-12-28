"""Open a local terminal connected to an active seat's login account."""
import os
import pwd
import re
import shutil
import subprocess

from ..handoff import FIND_DISPLAY


def terminal_command(seat_id):
    if not re.fullmatch(r"seat[0-9]+", seat_id):
        raise ValueError("Invalid seat")
    for name, flag in (("konsole", "-e"), ("gnome-terminal", "--"), ("xfce4-terminal", "-x"),
                       ("kitty", "--"), ("foot", "--"), ("xterm", "-e")):
        executable = shutil.which(name)
        if executable:
            break
    else:
        raise ValueError("Install a terminal such as Konsole or xterm.")
    if seat_id == os.environ.get("XDG_SEAT", "seat0"):
        return [executable]
    unit = f"multiseat-{seat_id}.service"
    result = subprocess.run(["systemctl", "show", unit, "-p", "User", "-p", "ActiveState"],
                            capture_output=True, text=True, timeout=4, check=True)
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if props.get("ActiveState") != "active" or not props.get("User"):
        raise ValueError(f"{seat_id} is not running a managed desktop. Apply the layout first.")
    user = pwd.getpwnam(props["User"])
    if user.pw_uid == 0:
        raise ValueError("Cannot open a root seat.")
    runtime = f"/run/user/{user.pw_uid}"
    return [executable, flag, "/usr/bin/sudo", "-H", "-u", user.pw_name, "--", "/usr/bin/env",
            f"XDG_RUNTIME_DIR={runtime}", f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
            f"XDG_SEAT={seat_id}", f"MULTISEAT_SEAT={seat_id}", "XDG_SESSION_TYPE=wayland",
            "WAYLAND_DISPLAY=wayland-0", "/bin/bash", "-c",
            FIND_DISPLAY + '\ncd "$HOME" && exec /bin/bash -il']
