"""Root service so the manager works from any seat. Members of group `multiseat`
(root-equivalent!) may control it over a unix socket."""
import fcntl
import grp
import json
import os
import pwd
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

from . import agent
from .selfexe import command
from .model import Layout, LayoutError, system_layout_path

SOCKET = Path("/run/multiseatd/agent.sock")
VERBS = {"apply", "preview", "teardown", "save-layout", "takeover", "confirm", "revert"}
DM = "display-manager.service"
MARKER = Path("/run/multiseat/takeover")
PENDING = Path("/run/multiseat/pending.json")
REVERT = ("systemctl stop 'multiseat-seat*' 'multiseat-dlm*'; "
          "drm=; if grep -qs '/drm/' /run/udev/rules.d/72-zz-multiseat.rules; then drm=yes; fi; "
          "rm -f /run/udev/rules.d/72-zz-multiseat.rules /run/multiseat/devices.json /var/lib/multiseat/applied.json; "
          "udevadm control --reload-rules; "
          "udevadm trigger -s input -s hidraw -s sound -s video4linux; "
          f'if test -n "$drm" || test -e {MARKER}; then udevadm trigger -s drm; fi; '
          f"if test -e {MARKER}; then rm -f {MARKER}; systemctl restart {DM}; fi")


def takeover(payload):
    """Replace the desktop with managed seats."""
    check = agent.execute("preview", payload)
    if not check["ok"]:
        return check
    MARKER.parent.mkdir(parents=True, exist_ok=True)
    MARKER.touch()
    subprocess.run(["systemctl", "stop", DM], check=True, timeout=20)
    return agent.execute("apply", payload)


def restore(layout):
    layout.seat("seat0").managed = False
    layout.mode = "auto"
    data = {"layout": layout.to_dict()}
    result = agent.execute("teardown", data)
    if not PENDING.exists():
        agent.execute("save-layout", data)
    MARKER.unlink(missing_ok=True)
    subprocess.run(["systemctl", "restart", DM], check=False)
    return result


def _do(verb, payload):
    """Apply a layout, choosing between normal, takeover and back-to-desktop."""
    layout = Layout.from_dict(payload["layout"])
    extra = any(seat.id != "seat0" for seat in layout.enabled_seats())
    if verb == "teardown" and not MARKER.exists():
        return agent.execute("teardown", payload)
    if verb == "teardown" or (MARKER.exists() and not extra):
        return restore(layout)
    if MARKER.exists() and not layout.seat("seat0").managed:
        # sharing moved off your GPU: bring the desktop back, then start the rest
        agent.execute("teardown", payload)
        MARKER.unlink(missing_ok=True)
        subprocess.run(["systemctl", "restart", DM], check=False)
    if layout.seat("seat0").managed and not MARKER.exists():
        result = takeover(payload)
    else:
        result = agent.execute("apply", payload)
    if result["ok"] and not PENDING.exists():
        agent.execute("save-layout", payload)
    return result


def _previous(new):
    try:
        current = Layout.load(system_layout_path())
        if MARKER.exists() or agent.AppliedState.load().seats:
            return current
        return Layout.new(current.seat("seat0").account_name)
    except LayoutError:
        seat0 = Layout.from_dict(new).seat("seat0")
        layout = Layout.new(seat0.account_name)
        return layout


def _arm(previous, seconds, proposed):
    PENDING.parent.mkdir(parents=True, exist_ok=True)
    temp = PENDING.with_suffix(".tmp")
    temp.write_text(json.dumps({"deadline": time.time() + seconds,
                                "previous": previous.to_dict(), "proposed": proposed}))
    temp.chmod(0o644)
    temp.replace(PENDING)
    root = Path(__file__).resolve().parent.parent
    subprocess.run(["systemd-run", "--unit=multiseatd-revert", "--collect", f"--on-active={seconds}s",
                    "--timer-property=AccuracySec=1s",
                    "/bin/sh", "-c", f"test -f {PENDING} || exit 0; PYTHONPATH={shlex.quote(str(root))} {shlex.join(command('multiseat.daemon', 'revert'))} || ({REVERT})"],
                   check=True)


def _disarm():
    subprocess.run(["systemctl", "stop", "multiseatd-revert.timer"], check=False)


def _prompt(layout):
    """Open the keep/revert window on the replaced desktop."""
    from .handoff import WAIT_FOR_DISPLAY
    from .backend import compatible_command
    # Use the compositor's session instead of opening another PAM login on seat0.
    subprocess.run(compatible_command(["systemd-run", "--collect", "--expand-environment=no",
                    f"--setenv=PYTHONPATH={Path(__file__).resolve().parent.parent}",
                    f"--uid={layout.seat('seat0').account_name}", "--setenv=XDG_SEAT=seat0",
                    "--", "/bin/sh", "-c", WAIT_FOR_DISPLAY, "multiseat-confirm",
                    *command("multiseat.gui.app", "--confirm-only")]), check=False)


def revert():
    try:
        pending = json.loads(PENDING.read_text())
    except FileNotFoundError:
        return agent._result(True, log=["No pending changes"])
    except (OSError, ValueError):
        return agent._result(False, errors=["Cannot read rollback state"])
    try:
        PENDING.unlink()
    except FileNotFoundError:
        return agent._result(True)
    return _do("apply", {"layout": pending["previous"]})


def handle(verb, payload):
    if verb not in VERBS:
        return agent._result(False, errors=["unsupported request"])
    if verb == "confirm":
        waiting = json.loads(PENDING.read_text()) if PENDING.exists() else None
        if not waiting or time.time() >= waiting["deadline"]:
            return agent._result(False, errors=["Confirmation expired."])
        if "proposed" in waiting:
            saved = agent.execute("save-layout", {"layout": waiting["proposed"]})
            if not saved["ok"]:
                return saved
        PENDING.unlink()
        _disarm()
        return agent._result(True, log=["changes kept"])
    if verb == "revert":
        result = revert()
        _disarm()
        return result
    if PENDING.exists() and verb != "preview":
        return agent._result(False, errors=["Keep or revert the current switch first."])
    if verb not in ("apply", "takeover"):
        return _do(verb, payload) if verb == "teardown" else agent.execute(verb, payload)

    new = payload["layout"]
    layout = Layout.from_dict(new)
    check = agent.execute("preview", payload)
    if not check["ok"]:
        return check
    previous = _previous(new)
    replacing = layout.seat("seat0").managed and (
        not MARKER.exists() or any(a["kind"] == "start_unit" and a["scope"] == "seat0"
                                   for a in check.get("plan", {}).get("actions", [])))
    try:
        _arm(previous, 60, new)
    except Exception:
        PENDING.unlink(missing_ok=True)
        raise
    try:
        result = _do("apply", payload)
    except Exception:
        try:
            revert()
        finally:
            _disarm()
        raise
    if not result["ok"]:
        restored = revert()
        _disarm()
        if not restored["ok"]:
            result["errors"].extend(restored["errors"])
    elif replacing:
        _prompt(layout)
    return result


def allowed(uid):
    if uid == 0:
        return True
    user = pwd.getpwuid(uid)
    group = grp.getgrnam("multiseat")
    return group.gr_gid in os.getgrouplist(user.pw_name, user.pw_gid)


def grant_current_members():
    """Allow already-authorized accounts even before their next desktop login."""
    entries = []
    for name in grp.getgrnam("multiseat").gr_mem:
        try:
            uid = pwd.getpwnam(name).pw_uid
        except KeyError:
            continue
        if uid and allowed(uid):
            entries.append(f"u:{uid}:rw")
    if entries:
        try:
            subprocess.run(["/usr/bin/setfacl", "-m", ",".join(entries), str(SOCKET)],
                           check=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"Using group permissions only: {error}", file=sys.stderr)


def serve():
    SOCKET.parent.mkdir(parents=True, exist_ok=True)
    SOCKET.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(SOCKET))
        shutil.chown(SOCKET, group="multiseat")
        SOCKET.chmod(0o660)
        grant_current_members()
        server.listen()
        while True:
            conn, _ = server.accept()
            with conn:
                try:
                    conn.settimeout(10)
                    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    if not allowed(struct.unpack("3i", creds)[1]):
                        raise PermissionError("not in group multiseat")
                    request = json.loads(conn.makefile().readline())
                    with open("/run/multiseat-update.lock", "a") as lock:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError:
                            reply = agent._result(False, errors=["Update in progress. Try again shortly."])
                        else:
                            reply = handle(request["verb"], request.get("payload") or {})
                except Exception as error:
                    reply = agent._result(False, errors=[str(error)])
                try:
                    conn.sendall(json.dumps(reply).encode() + b"\n")
                except OSError:
                    pass  # the caller's desktop may have just been replaced


if __name__ == "__main__":
    if sys.argv[1:] == ["revert"]:
        sys.exit(0 if revert()["ok"] else 1)
    serve()
