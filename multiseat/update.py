"""`multiseat update`: fetch the newest release from GitHub and run its installer."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from . import __version__
from ._repo import REPO
from .model import cache_home

NAME = "multiseat-setup"


def _get(url):
    with urllib.request.urlopen(url, timeout=60) as reply:
        return reply.read()


def latest():
    return json.loads(_get(f"https://api.github.com/repos/{REPO}/releases/latest"))


def newer(tag, current):
    def key(version):
        return [int(part) for part in version.lstrip("v").split(".")]
    try:
        return key(tag) > key(current)
    except ValueError:  # development builds never prompt
        return False


def _digest(asset, assets):
    digest = asset.get("digest")
    if not digest and "SHA256SUMS" in assets:
        sums = dict(reversed(line.split()) for line in _get(assets["SHA256SUMS"]["browser_download_url"]).decode().splitlines())
        digest = "sha256:" + sums.get(NAME, "")
    return digest


def replace_installer(release, progress=None):
    """Stage beside the running executable so replacement is atomic on Linux."""
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Only a compiled installer can replace itself.")
    path = os.path.realpath(sys.executable)
    download(release, path, os.stat(path).st_mode & 0o777, progress)
    return path


def download(release, path, mode=0o700, progress=None):
    """Write a verified installer atomically, without buffering the binary in RAM."""
    assets = {a["name"]: a for a in release["assets"]}
    asset = assets[NAME]
    expected = _digest(asset, assets)
    checksum = hashlib.sha256()
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as folder:
        staged = os.path.join(folder, NAME)
        with urllib.request.urlopen(asset["browser_download_url"], timeout=60) as reply, open(staged, "wb") as out:
            total = int(reply.headers.get("Content-Length") or asset.get("size") or 0)
            while chunk := reply.read(256 * 1024):
                out.write(chunk)
                checksum.update(chunk)
                if progress:
                    progress(out.tell(), total)
        if expected != "sha256:" + checksum.hexdigest():
            raise ValueError("Installer checksum mismatch. The original installer was kept.")
        os.chmod(staged, mode)
        os.replace(staged, path)


def installer_env():
    env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def launch(path, *args):
    return subprocess.call([path, *args], env=installer_env())


def installer_path():
    return cache_home() / "multiseat" / "updates" / NAME


def cleanup_installer():
    path = installer_path()
    if not path.parent.is_symlink():
        path.unlink(missing_ok=True)


def package_managed():
    """Only allow automatic replacement of a known standalone installation."""
    try:
        owner = subprocess.run(["pacman", "-Qo", "/opt/multiseat/uninstall.sh"],
                               capture_output=True, timeout=15)
    except FileNotFoundError:
        return not Path("/var/lib/multiseat/install/standalone").is_file()
    return owner.returncode != 1


def available_update():
    """Read release metadata only. Local development builds use their base version."""
    release = latest()
    return release if eligible(release) else None


def eligible(release):
    tag = release["tag_name"]
    if release.get("draft") or release.get("prerelease") or not re.fullmatch(r"v?\d+\.\d+\.\d+", tag):
        return False
    base, suffix, _ = __version__.partition("-")
    return newer(tag, base) or (bool(suffix) and tag.lstrip("v") == base)


def check_and_download(progress=None, *, release=None):
    """Download the specific release offered to the user."""
    if release is None:
        release = available_update()
    if not release or not eligible(release):
        return None
    tag = release["tag_name"]
    if Path("/opt/multiseat/uninstall.sh").exists():
        if package_managed():
            raise RuntimeError(f"{tag} is available. Use your package manager to update Multiseat.")
    if busy():
        raise RuntimeError("Stop extra seats and finish pending changes before installing the update.")
    path = installer_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise OSError("The update directory is a symbolic link.")
    if progress:
        progress(0, 0)
    download(release, path, progress=progress)
    return path


def open_installer(path):
    return subprocess.Popen([str(path), "--this-version"], env=installer_env(), start_new_session=True)


TIMER = "multiseat-update.timer"


def timer_enabled():
    result = subprocess.run(["systemctl", "is-enabled", TIMER], capture_output=True,
                            text=True, timeout=10)
    if result.stdout.strip() not in ("enabled", "disabled"):
        raise RuntimeError("Automatic updates require the standalone installation.")
    return result.stdout.strip() == "enabled"


def set_timer(enabled):
    result = subprocess.run(["pkexec", "/usr/bin/systemctl", "enable" if enabled else "disable",
                             "--now", TIMER], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "Administrator approval was declined.")
    if timer_enabled() != enabled:
        raise RuntimeError("The update timer setting did not change.")
    return enabled


def run_release(release, *args):
    """Download a release's installer, check it, and run it."""
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, NAME)
        try:
            download(release, path)
        except ValueError as error:
            print(error)
            return 1
        if "--automatic" in args and busy():
            print("Update deferred: system became busy during download.")
            return 0
        return launch(path, *args)


def offer(args):
    """Ask an installer's user about a newer release. None means: carry on."""
    try:
        release = latest()
        tag = release["tag_name"]
        if not newer(tag, __version__):
            return None
        answer = input(f"This installer is {__version__}; {tag} is available. Install {tag} instead? [y/N] ")
        if not answer.strip().lower().startswith("y"):
            return None
    except (OSError, ValueError, KeyError, EOFError):
        return None  # offline or non-interactive
    if not getattr(sys, "frozen", False):
        return run_release(release, "--this-version", *args)
    try:
        return launch(replace_installer(release), "--cli", "--this-version", *args)
    except (OSError, ValueError, KeyError) as error:
        print(f"Installer update failed: {error}")
        return 1


def main():
    if package_managed():
        print("Use the original installation method to update Multiseat.")
        return 1
    release = available_update()
    if not release:
        print(f"Already up to date ({__version__}).")
        return 0
    if busy():
        print("Stop extra seats and finish pending changes before updating.")
        return 1
    return run_release(release, "--this-version")


def busy():
    """Fail closed if systemd cannot confirm the machine is idle."""
    if any(Path(path).exists() for path in (
        "/run/multiseat/pending.json", "/run/multiseat/takeover", "/var/lib/pacman/db.lck"
    )):
        return True
    units = subprocess.run(
        ["systemctl", "list-units", "--no-legend", "--plain", "--no-pager",
         "--state=active,activating,deactivating,reloading",
         "multiseat-seat*.service", "multiseat-dlm*.service", "multiseatd-revert.service"],
        check=True, capture_output=True, text=True, timeout=10)
    return bool(units.stdout.strip())


def automatic():
    """Only the standalone installer's root timer invokes this path."""
    import fcntl
    if os.geteuid() != 0:
        print("Automatic updates run through multiseat-update.timer.")
        return 1
    # Never overwrite a package-managed installation.
    if package_managed():
        print("Skipping update: package ownership is managed or unknown.")
        return 0
    if busy():
        print("Update deferred: seats or package manager busy.")
        return 0
    release = latest()
    tag = release["tag_name"]
    if release.get("draft") or release.get("prerelease") or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        return 0
    if not newer(tag, __version__):
        print(f"Already up to date ({__version__}).")
        return 0
    url = f"https://github.com/{REPO}/releases/download/{tag}/{NAME}"
    assets = [a for a in release["assets"] if a["name"] == NAME]
    if len(assets) != 1 or assets[0]["browser_download_url"] != url or not assets[0].get("digest"):
        print("Release lacks a verified installer asset.")
        return 1
    with open("/run/multiseat-update.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Update deferred: another operation is running.")
            return 0
        if busy():
            return 0
        print(f"Updating {__version__} to {tag}", flush=True)
        return run_release(release, "--cli", "--this-version", "--automatic")
