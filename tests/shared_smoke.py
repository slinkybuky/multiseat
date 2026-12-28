"""Run as a normal user with Labwc installed. Uses only private headless outputs."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack


def start(stack, env, *args):
    process = subprocess.Popen(args, env=env)
    stack.callback(process.wait, timeout=3)
    stack.callback(process.terminate)
    return process


def run():
    if os.getuid() == 0:
        raise SystemExit("Run this test as an ordinary user")
    labwc = shutil.which("labwc") or "/opt/multiseat/stack/bin/labwc"
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp)
        helper = root / "display"
        subprocess.run(["bash", Path(__file__).resolve().parents[1] / "shared/build.sh", helper], check=True)
        notify = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
        notify.bind(str(root / "notify"))
        notify.settimeout(4)
        env = dict(PATH=os.environ["PATH"], WLR_BACKENDS="headless", WLR_RENDERER="pixman")
        for name, count in (("host", "2"), ("guest", "1")):
            home = root / name
            home.mkdir(mode=0o700)
            server = start(stack, dict(env, HOME=str(home), XDG_RUNTIME_DIR=str(home),
                                       WLR_HEADLESS_OUTPUTS=count), labwc, "-C", home)
            for _ in range(100):
                if (home / "wayland-0").is_socket():
                    break
                if server.poll() is not None:
                    raise RuntimeError(f"{name} failed to start")
                time.sleep(.03)
            else:
                raise TimeoutError(name)

        host, guest = root / "host/wayland-0", root / "guest/wayland-0"
        one, two = "HEADLESS-1", "HEADLESS-2"
        assert subprocess.run([helper, "--probe", guest, two, one], env=env, timeout=3).returncode != 0
        start(stack, dict(env, HOME=str(guest.parent), XDG_RUNTIME_DIR=str(guest.parent),
                          WAYLAND_DISPLAY="wayland-0"), "weston-simple-shm")
        for main, target in ((one, two), (two, one)):
            with ExitStack() as viewer:
                process = start(viewer, dict(env, NOTIFY_SOCKET=notify.getsockname()),
                                helper, host, guest, main, target)
                assert b"READY=1" in notify.recv(512)
                samples = set()
                for _ in range(16):
                    for fd in Path(f"/proc/{process.pid}/fd").iterdir():
                        if "multiseat-frame" in os.readlink(fd):
                            with fd.open("rb") as frame:
                                samples.add(hash(frame.read(1280 * 720 * 4)))
                    time.sleep(.05)
                assert len(samples) > 3, "no moving frames"
                print(target, len(samples), "distinct frames")


if __name__ == "__main__":
    run()
