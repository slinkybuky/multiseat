"""Compiled installer: carries the app and scripts, and runs them as root."""
import os
import subprocess
import sys

from multiseat import __version__
from multiseat.update import offer


def main():
    args = sys.argv[1:]
    payload = os.path.join(getattr(sys, "_MEIPASS", ""), "payload")
    if args == ["--export-package"]:
        import shutil
        for name in ("app.tar.gz", "stack.tar.gz", "uninstall.sh"):
            shutil.copyfile(os.path.join(payload, name), name)
        return 0
    graphical = os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")
    if "--cli" in args:
        args.remove("--cli")
    elif graphical and os.geteuid() != 0 and "--version" not in args:
        original = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        os.environ.pop("LD_LIBRARY_PATH", None)  # system tools must use system libraries
        if original:
            os.environ["LD_LIBRARY_PATH"] = original
        from multiseat.setup_gui import run
        return run(os.path.join(payload, "install.sh"), check_updates="--this-version" not in args)
    if "--version" in args:
        print(__version__)
        return 0
    if "--this-version" in args:  # skip the update prompt
        args.remove("--this-version")
    else:
        result = offer(args)
        if result is not None:
            return result
    if "--automatic" not in args and not {"--auto-updates", "--no-auto-updates"}.intersection(args):
        args.append("--no-auto-updates" if "--this-version" in sys.argv else "--auto-updates")
    if os.geteuid() != 0:
        os.execvp("sudo", ["sudo", sys.executable, "--cli", "--this-version", *args])
    env = dict(os.environ)
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    env.pop("LD_LIBRARY_PATH", None)
    if original:
        env["LD_LIBRARY_PATH"] = original
    return subprocess.call(["bash", os.path.join(payload, "install.sh"), *args], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
