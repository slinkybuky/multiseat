"""Live device-to-seat assignment through runtime udev rules."""
import json
import os
import subprocess
import time
from pathlib import Path

from .discovery import usb_parent
from .handoff import wait_release

RULES = Path("/run/udev/rules.d/72-zz-multiseat.rules")
STATE = Path("/run/multiseat/devices.json")
SUBSYSTEMS = ("input", "sound", "video4linux", "hidraw", "drm")


def _q(value):
    return "".join(c for c in str(value) if c not in '"*?[]|\\\n')


def match_for(device, *, split=False):
    a = device.attrs
    if not split and a.get("uniq"):  # Bluetooth: stable across reconnects
        return f'ATTRS{{uniq}}==i"{_q(a["uniq"])}"'
    if not split and a.get("hid_uniq"):
        return f'ENV{{HID_UNIQ}}==i"{_q(a["hid_uniq"])}"'
    if not split and a.get("vid") and a.get("serial"):
        return (f'ATTRS{{idVendor}}=="{_q(a["vid"])}", ATTRS{{idProduct}}=="{_q(a["pid"])}", '
                f'ATTRS{{serial}}=="{_q(a["serial"])}"')
    path = a.get("sysfs") or device.path
    if not split and a.get("input_group") and a.get("usb"):
        path = a["usb"]
    if device.category == "audio" and path:
        parent = usb_parent(Path(path))
        if parent and (parent / "serial").is_file():  # survives replugging elsewhere
            return f'ATTRS{{serial}}=="{_q((parent / "serial").read_text().strip())}"'
    if not path.startswith("/sys/devices/"):
        return None
    base = _q(path[4:])
    return f'DEVPATH=="{base}|{base}/*"'


def assignments(layout):
    """Map udev matches to seat, trigger path and optional controller policy."""
    active = {s.id for s in layout.enabled_seats()}
    found = {}
    owners = {}
    controllers = set()
    for d in layout.devices:
        if group := d.attrs.get("input_group"):
            owners.setdefault(group, set()).add(d.seat_id)
            if "Gamepad" in d.kind and (d.attrs.get("usb") or d.attrs.get("hid") or d.attrs.get("uniq")):
                controllers.add(group)
    for d in layout.devices:
        group = d.attrs.get("input_group")
        controller = "Gamepad" in d.kind or group in controllers
        if d.seat_id not in active:
            continue
        # Even a controller on the main seat must not expose a world-readable
        # joystick to guests. Remove this policy when the last guest leaves.
        if d.seat_id == "seat0" and (group not in controllers or len(active) < 2):
            continue
        if d.category == "monitor":
            # a seat with its own GPU needs the card itself; leased seats do not
            sysfs = d.attrs.get("sysfs", "")
            if d.connected and layout.seat(d.seat_id).display_mode not in ("lease", "shared") and "/drm/" in sysfs:
                gpu = sysfs.split("/drm/")[0]
                found[f'DEVPATH=="{_q(gpu[4:])}/drm/*"'] = (d.seat_id, gpu)
            continue
        split = group and len(owners[group]) > 1
        # A receiver-wide serial rule would also move the siblings left on seat0.
        if split and not d.connected:
            continue
        match = match_for(d, split=split)
        if match:
            # Sibling functions may share both the serial and the USB path.
            scope = ("video4linux" if d.kind == "Camera" else
                     "sound" if d.category == "audio" else "input|hidraw")
            path = d.attrs.get("sysfs") or d.path
            if not split and group:
                path = d.attrs.get("hid") or d.attrs.get("usb") or path
            value = (d.seat_id, path, "gamepad") if controller else (d.seat_id, path)
            if d.attrs.get("hid") or d.attrs.get("uniq"):
                # hidraw is a sibling of input, so ATTRS{uniq} cannot match it.
                # For a split controller the raw interface follows the gamepad.
                scope = "input"
                if not split or "Gamepad" in d.kind:
                    hid = d.attrs.get("hid") or path
                    uniq = d.attrs.get("hid_uniq") or d.attrs.get("uniq")
                    if uniq:
                        raw = f'ENV{{HID_UNIQ}}==i"{_q(uniq)}"'
                    else:
                        raw = f'DEVPATH=="{_q(hid[4:])}/*"'
                    found[f'SUBSYSTEM=="hidraw", {raw}'] = (d.seat_id, hid, *value[2:])
            found[f'SUBSYSTEM=="{scope}", {match}'] = value
    return found


def rules_text(found):
    lines = []
    if any('ENV{HID_UNIQ}' in match for match in found):
        # Import before the matching rule: udev checks ENV before IMPORT on
        # a single line. Input children inherit the value from inputN.
        lines.append('SUBSYSTEM=="input|hidraw", KERNELS=="0005:*", IMPORT{parent}="HID_UNIQ"')
    for match, (seat, _, *policy) in sorted(found.items()):
        if match.startswith('SUBSYSTEM=='):
            scope, match = match.split(", ", 1)
        else:
            scope = 'SUBSYSTEM=="drm"' if match.endswith('/drm/*"') else 'SUBSYSTEM=="input|hidraw"'
        lines.append(f'{scope}, {match}, TAG+="seat", ENV{{ID_SEAT}}="{seat}"')
        if policy == ["gamepad"]:
            # js* defaults to world-readable; event* often grants the input
            # group access. Let logind grant only the active seat user access.
            lines.append(f'{scope}, {match}, KERNEL=="event*|js*|hidraw*", '
                         'GROUP:="root", MODE:="0660", TAG+="uaccess"')
        if scope in ('SUBSYSTEM=="input|hidraw"', 'SUBSYSTEM=="input"'):
            lines.append(f'SUBSYSTEM=="input", KERNEL=="input*", {match}, TAG+="master-of-seat"')
    return "\n".join(lines) + "\n"


def _device_owner(node, run):
    info = run(["udevadm", "info", "--query=property", "--name", node],
               check=True, capture_output=True, text=True, timeout=4)
    return next((line[8:] for line in info.stdout.splitlines()
                 if line.startswith("ID_SEAT=")), "seat0")


def drm_owner(card, run=subprocess.run):
    return _device_owner(f"/dev/dri/{card}", run)


def _controller_nodes(path):
    nodes = set()
    for pattern, folder in (("event[0-9]*", "/dev/input"), ("js[0-9]*", "/dev/input"),
                            ("hidraw[0-9]*", "/dev")):
        for node in Path(path).rglob(pattern):
            if (node / "dev").is_file():
                nodes.add(f"{folder}/{node.name}")
    return nodes


def _controller_readers(nodes, proc=Path("/proc")):
    """Permissions cannot revoke a file descriptor an application already has."""
    readers = set()
    for process in proc.iterdir():
        if not process.name.isdigit():
            continue
        try:
            if process.stat().st_uid == 0:
                continue
            for fd in (process / "fd").iterdir():
                try:
                    target = os.readlink(fd).removesuffix(" (deleted)")
                except OSError:
                    continue
                if target in nodes:
                    readers.add((process / "comm").read_text().strip())
                    break
        except OSError:
            continue  # process exited
    return readers


def _wait_for_controllers(nodes):
    if not nodes:
        return
    deadline = time.monotonic() + 2
    while readers := _controller_readers(nodes):
        if time.monotonic() >= deadline:
            raise RuntimeError("Controller still open in " + ", ".join(sorted(readers))
                               + ". Close those apps and retry the switch.")
        time.sleep(0.2)


def sync(layout, run=subprocess.run):
    """Write the rules, then unplug/replug (in software) only devices that moved."""
    new = assignments(layout)
    try:
        old = {k: tuple(v) for k, v in json.loads(STATE.read_text()).items()}
    except (OSError, ValueError):
        old = {}
    RULES.parent.mkdir(parents=True, exist_ok=True)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    cards = {}
    for match in set(old) | set(new):
        if not match.endswith('/drm/*"'):
            continue
        gpu = Path((new.get(match) or old[match])[1])
        expected = new.get(match, ("seat0",))[0]
        for node in (gpu / "drm").glob("card[0-9]*"):
            if node.name[4:].isdigit():
                cards[node.name] = (expected, str(gpu))
    retry = {gpu for card, (seat, gpu) in cards.items() if drm_owner(card, run) != seat}
    # Scope the synthetic unplug too, so moving video does not interrupt audio.
    scopes = {gpu: {"drm"} for gpu in retry}
    check_nodes = set()
    controllers = {}
    for key in set(new) | set(old):
        if new.get(key) == old.get(key):
            continue
        seat, path, *policy = new.get(key) or old[key]
        if key.startswith('SUBSYSTEM=="'):
            subsystems = key.split('"', 2)[1].split("|")
        else:
            # Old unscoped rules need one full refresh on migration.
            subsystems = ("drm",) if key.endswith('/drm/*"') else SUBSYSTEMS
        if policy == ["gamepad"] and key in new and path.startswith("/sys/devices/") and Path(path).exists():
            nodes = {node for node in _controller_nodes(path)
                     if ("input" if node.startswith("/dev/input/") else "hidraw") in subsystems}
            controllers.update(dict.fromkeys(nodes, seat))
            if old.get(key, ("seat0",))[0] != seat:
                check_nodes.update(nodes)
        scopes.setdefault(path, set()).update(subsystems)
    moved = sorted(p for p in scopes if p and Path(p).exists())

    def trigger(action):
        for path in moved:
            run(["udevadm", "trigger", f"--parent-match={path}", f"--action={action}",
                 *[f"--subsystem-match={s}" for s in sorted(scopes[path])]], check=True, timeout=8)
        run(["udevadm", "settle", "--timeout=8"], check=True, timeout=10)

    # The old desktop must see removal under the OLD rules, then have
    # a chance to close the card before logind announces the new seat.
    try:
        if moved:
            trigger("remove")
            _wait_for_controllers(check_nodes)
            wait_release([card for card, (_, gpu) in cards.items() if gpu in moved])
        # Rollback needs the attempted mapping even if adding the device fails.
        STATE.write_text(json.dumps(new))
        if new:
            temp = RULES.with_suffix(".tmp")
            temp.write_text(rules_text(new))
            temp.replace(RULES)
        else:
            RULES.unlink(missing_ok=True)
        run(["udevadm", "control", "--reload-rules"], check=True, timeout=5)
    finally:
        if moved:
            trigger("add")
    for node, expected in controllers.items():
        try:
            info = Path(node).stat()
        except FileNotFoundError:
            continue  # unplugged during the switch
        if info.st_gid != 0 or info.st_mode & 0o007:
            raise RuntimeError(f"{node} still allows shared controller access. Check conflicting udev rules.")
        actual = _device_owner(node, run)
        if actual != expected:
            raise RuntimeError(f"{node} is on {actual}, expected {expected}. Check controller rules.")
    for card, (seat, _) in cards.items():
        actual = drm_owner(card, run)
        if actual != seat:
            raise RuntimeError(f"{card} is still on {actual}, expected {seat}. Check conflicting udev seat rules.")
    return [f"moved {p}" for p in moved]
