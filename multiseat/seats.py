"""Live device-to-seat assignment through runtime udev rules."""
import json
import subprocess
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
        return f'ATTRS{{uniq}}=="{_q(a["uniq"])}"'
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
    """{rule match: seat} for every device that belongs outside seat0."""
    active = {s.id for s in layout.enabled_seats()}
    found = {}
    owners = {}
    for d in layout.devices:
        if group := d.attrs.get("input_group"):
            owners.setdefault(group, set()).add(d.seat_id)
    for d in layout.devices:
        if d.seat_id == "seat0" or d.seat_id not in active:
            continue
        if d.category == "monitor":
            # a seat with its own GPU needs the card itself; leased seats do not
            sysfs = d.attrs.get("sysfs", "")
            if d.connected and layout.seat(d.seat_id).display_mode != "lease" and "/drm/" in sysfs:
                gpu = sysfs.split("/drm/")[0]
                found[f'DEVPATH=="{_q(gpu[4:])}/drm/*"'] = (d.seat_id, gpu)
            continue
        group = d.attrs.get("input_group")
        split = group and len(owners[group]) > 1
        # A receiver-wide serial rule would also move the siblings left on seat0.
        if split and not d.connected:
            continue
        match = match_for(d, split=split)
        if match:
            # Sibling functions may share both the serial and the USB path.
            scope = ("video4linux" if d.kind == "Camera" else
                     "sound" if d.category == "audio" else "input|hidraw")
            match = f'SUBSYSTEM=="{scope}", {match}'
            path = d.attrs.get("sysfs") or d.path
            if group and not split and d.attrs.get("usb"):
                path = d.attrs["usb"]
            found[match] = (d.seat_id, path)
    return found


def rules_text(found):
    lines = []
    for match, (seat, _) in sorted(found.items()):
        if match.startswith('SUBSYSTEM=='):
            scope, match = match.split(", ", 1)
        else:
            scope = 'SUBSYSTEM=="drm"' if match.endswith('/drm/*"') else 'SUBSYSTEM=="input|hidraw"'
        lines.append(f'{scope}, {match}, TAG+="seat", ENV{{ID_SEAT}}="{seat}"')
        if scope == 'SUBSYSTEM=="input|hidraw"':
            lines.append(f'SUBSYSTEM=="input", KERNEL=="input*", {match}, TAG+="master-of-seat"')
    return "\n".join(lines) + "\n"


def drm_owner(card, run=subprocess.run):
    info = run(["udevadm", "info", "--query=property", "--name", f"/dev/dri/{card}"],
               check=True, capture_output=True, text=True, timeout=4)
    return next((line[8:] for line in info.stdout.splitlines()
                 if line.startswith("ID_SEAT=")), "seat0")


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
    for key in set(new) | set(old):
        if new.get(key, ("seat0",))[0] == old.get(key, ("seat0",))[0]:
            continue
        path = (new.get(key) or old[key])[1]
        if key.startswith('SUBSYSTEM=="'):
            subsystems = key.split('"', 2)[1].split("|")
        else:
            # Old unscoped rules need one full refresh on migration.
            subsystems = ("drm",) if key.endswith('/drm/*"') else SUBSYSTEMS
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
    for card, (seat, _) in cards.items():
        actual = drm_owner(card, run)
        if actual != seat:
            raise RuntimeError(f"{card} is still on {actual}, expected {seat}. Check conflicting udev seat rules.")
    return [f"moved {p}" for p in moved]
