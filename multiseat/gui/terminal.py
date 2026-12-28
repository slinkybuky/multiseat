"""Open a local terminal connected to an active seat's login account."""
import base64
import os
import pwd
import re
import shutil
import subprocess

from ..handoff import WAIT_FOR_DISPLAY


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
    # Keep authentication and connection failures visible in the local terminal.
    wrapper = """
cd / || exit 1
"$@"
status=$?
if [ "$status" -ne 0 ]; then
    printf 'Seat terminal exited with status %s. Press Enter to close.' "$status"
    read -r answer
fi
exit "$status"
"""
    # Konsole may expand $HOME and other named variables in -e arguments
    # before sudo changes users. Pass the constant script as opaque data.
    payload = base64.b64encode(WAIT_FOR_DISPLAY.encode()).decode("ascii")
    bootstrap = 'exec /bin/sh -c "$(printf %s "$1" | /usr/bin/base64 -d)" seat-shell /bin/bash -il'
    return [executable, flag, "/bin/sh", "-c", wrapper, "seat-terminal",
            "/usr/bin/sudo", "-H", "-u", user.pw_name, "--", "/usr/bin/env", "-i",
            "PATH=/usr/local/bin:/usr/bin:/bin", "SHELL=/bin/bash",
            f"HOME={user.pw_dir}", f"USER={user.pw_name}", f"LOGNAME={user.pw_name}",
            f"TERM={os.environ.get('TERM') or 'xterm-256color'}",
            f"LANG={os.environ.get('LANG') or 'C.UTF-8'}",
            f"XDG_SEAT={seat_id}", f"MULTISEAT_SEAT={seat_id}", "XDG_SESSION_TYPE=wayland",
            "/bin/sh", "-c", bootstrap, "seat-bootstrap", payload]
