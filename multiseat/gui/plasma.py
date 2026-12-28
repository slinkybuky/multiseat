"""Optional, per-user KWin device selection for dedicated-GPU setups."""
import os
import re
from pathlib import Path

from ..model import config_home

MARK = "# Managed by Multiseat: dedicated GPU for Plasma\n"


def path():
    return config_home() / "plasma-workspace/env/90-multiseat-gpu.sh"


def enabled():
    try:
        return path().read_text().startswith(MARK)
    except (OSError, UnicodeError):
        return False


def script(card):
    pci = Path(card.sysfs).name
    if not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}[.][0-7]", pci):
        raise ValueError("Cannot identify the desktop GPU by PCI address.")
    # card numbers can change after a reboot. If no connected display remains
    # on the selected GPU, leave KWin's normal device discovery in place.
    return MARK + r'''if [ "${XDG_SEAT:-seat0}" = seat0 ] && [ -z "${KWIN_DRM_DEVICES:-}" ]; then
    ms_node=$(readlink -f /dev/dri/by-path/pci-@PCI@-card 2>/dev/null) || ms_node=
    if [ -c "$ms_node" ]; then
        for ms_status in /sys/class/drm/"${ms_node##*/}"-*/status; do
            if [ -r "$ms_status" ] && grep -qx connected "$ms_status"; then
                export KWIN_DRM_DEVICES="$ms_node"
                break
            fi
        done
    fi
    unset ms_node ms_status
fi
'''.replace("@PCI@", pci)


def configure(card, enable):
    target = path()
    if target.is_symlink() or (target.exists() and not enabled()):
        raise ValueError(f"Not changing an unrelated file at {target}.")
    if enable:
        content = script(card)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x") as out:
            out.write(content)
        os.chmod(target, 0o700)
    else:
        target.unlink(missing_ok=True)
