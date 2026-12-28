"""Exercise the actual PAM-session launch script without changing live seats."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from multiseat import agent, backend, handoff, seats
from multiseat.gui import plasma
from multiseat.model import Device
from multiseat.planner import build_plan
from tests.test_planner import make_host, make_layout


class LaunchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ctl = self.root / "loginctl"
        ctl.write_text("""#!/bin/sh
case "$1:$4" in
    show-session:Seat) echo "$SEAT" ;;
    show-session:Active) if [ -f active ]; then echo yes; else echo no; fi ;;
    show-seat:ActiveSession) echo c9 ;;
    show-session:Class) echo "$CLASS" ;;
    activate:) [ "$2" = 41 ] || exit 1; touch active ;;
    *) exit 2 ;;
esac
""")
        ctl.chmod(0o755)

    def launch(self, seat="seat1", kind="greeter"):
        host = make_host()
        plan = build_plan(make_layout(), host, user_exists=lambda _: True)
        unit = next(a for a in plan.actions if a.kind == "start_unit")
        argv = backend.action_commands(unit, host)[0]
        self.assertIn("--expand-environment=no", argv)
        self.assertIn("--setenv=LIBSEAT_BACKEND=logind", argv)
        self.assertIn("--property=SyslogIdentifier=multiseat-seat1", argv)
        cmd = argv[argv.index("--") + 1:]
        cmd[cmd.index("multiseat-session")+1:] = ["/usr/bin/printf", "%s", "started"]
        env = dict(os.environ, PATH=f"{self.root}:/usr/bin", SEAT=seat, CLASS=kind,
                   XDG_SESSION_ID="41", XDG_SEAT="seat1")
        return subprocess.run(cmd, env=env, cwd=self.root, text=True, capture_output=True, timeout=5)

    def test_main_session_uses_active_vt(self):
        data = {"unit": "multiseat-seat0", "user": "main", "argv": ["labwc"],
                "env": {"XDG_SEAT": "seat0", "DRM_LEASE": "seat0-card1"}}
        with patch.object(Path, "read_text", return_value="tty7\n"):
            cmd = backend._systemd_run(data)
        self.assertIn("--property=TTYPath=/dev/tty7", cmd)
        self.assertIn("--setenv=XDG_VTNR=7", cmd)
        data["env"]["XDG_SEAT"] = "seat1"
        self.assertFalse(any("VTNR" in a or "TTYPath" in a for a in backend._systemd_run(data)))

    def test_greeter_to_desktop(self):
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / "active").exists())
        self.assertEqual(result.stdout, "started")

    def test_reject_foreign_user_session(self):
        result = self.launch(kind="user")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("active user", result.stderr)
        self.assertFalse((self.root / "active").exists())

    def test_refuse_main_seat(self):
        result = self.launch(seat="seat0")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "active").exists())

    def test_already_active(self):
        (self.root / "active").touch()
        self.assertEqual(self.launch(kind="user").stdout, "started")

    def test_ready_before_udev_reload(self):
        gpu = self.root / "gpu"
        (gpu / "drm/card0").mkdir(parents=True)
        rules = self.root / "devices.rules"
        rules.write_text("old rules")
        events = []

        def run(argv, **kw):
            if argv[1] == "trigger":
                events.append((argv[3], rules.read_text()))
        mapping = {'DEVPATH=="/devices/gpu/drm/*"': ("seat1", str(gpu))}
        with patch.object(seats, "STATE", self.root / "devices.json"), \
             patch.object(seats, "RULES", rules), \
             patch.object(seats, "assignments", return_value=mapping), \
             patch.object(seats, "drm_owner", side_effect=["seat0", "seat1"]), \
             patch.object(seats, "wait_release") as wait:
            seats.sync(make_layout(), run)
            wait.assert_called_once_with(["card0"])
        self.assertEqual(events[0], ("--action=remove", "old rules"))
        self.assertEqual(events[1], ("--action=add", seats.rules_text(mapping)))

    def test_receiver_split_does_not_claim_siblings(self):
        layout = make_layout()
        attrs = dict(input_group="receiver", vid="1234", pid="5678", serial="same",
                     usb="/sys/devices/receiver")
        layout.devices = [
            Device("k", "Keyboard", "Combo", "/sys/devices/receiver/input1", "seat1", attrs=attrs),
            Device("m", "Mouse", "Combo", "/sys/devices/receiver/input2", "seat0", attrs=attrs),
        ]
        rules = seats.rules_text(seats.assignments(layout))
        self.assertIn("receiver/input1", rules)
        self.assertNotIn("input2", rules)
        self.assertNotIn("serial", rules)
        layout.devices[1].seat_id = "seat1"
        self.assertIn("serial", seats.rules_text(seats.assignments(layout)))

    def test_camera_and_mic_share_path(self):
        layout = make_layout()
        path = "/sys/devices/usb1/1-2"
        layout.devices = [Device("cam", "Camera", "cam", path, "seat1"),
                          Device("mic", "Microphone", "mic", path, "seat1")]
        rules = seats.rules_text(seats.assignments(layout))
        self.assertIn('SUBSYSTEM=="sound"', rules)
        self.assertIn('SUBSYSTEM=="video4linux"', rules)
        self.assertNotIn("master-of-seat", rules)
        layout.devices[1].seat_id = "seat0"
        rules = seats.rules_text(seats.assignments(layout))
        self.assertNotIn("sound", rules)
        self.assertIn("video4linux", rules)

    def test_port_one_does_not_match_port_ten(self):
        rule = seats.match_for(Device("test", "Keyboard", "test", path="/sys/devices/usb1/1-1"))
        self.assertEqual(rule, 'DEVPATH=="/devices/usb1/1-1|/devices/usb1/1-1/*"')

    def test_busy_reason_survives_generic_kms_error(self):
        seat = SimpleNamespace(unit="multiseat-seat1", card="card0", seat_id="seat1")
        with patch.object(subprocess, "check_output", return_value=(
                "Could not take device: Device or resource busy\nERROR: not a KMS device.")), \
             patch.object(handoff, "master", return_value="kwin_wayland (pid 3)"):
            self.assertIn("kwin_wayland", handoff.failure(seat, 0))

    def test_plasma_setting_follows_physical_gpu(self):
        card = SimpleNamespace(sysfs="/sys/devices/pci0000:00/0000:01:00.0")
        with patch.object(plasma, "config_home", return_value=self.root):
            plasma.configure(card, True)
            self.assertTrue(plasma.enabled())
            script = plasma.path().read_text()
            self.assertIn("pci-0000:01:00.0-card", script)
            subprocess.run(["/bin/sh", "-n", str(plasma.path())], check=True)
            plasma.configure(card, False)
            self.assertFalse(plasma.path().exists())
            plasma.path().write_text("existing")
            with self.assertRaises(ValueError):
                plasma.configure(card, True)
            self.assertEqual(plasma.path().read_text(), "existing")

    def test_failure_stops_restart_loop_without_committing_state(self):
        from multiseat.backend import AppliedState
        events = []
        layout = make_layout()
        state = AppliedState(seats={"seat1": {"signature": "previous"}},
                             units=["multiseat-seat1"])
        def fake_action(executor, action):
            events.append(action.kind)
        def fake_sync(layout):
            events.append("sync")
            return []
        with patch.object(agent, "detect", return_value=make_host()), \
             patch.object(agent.os, "geteuid", return_value=0), \
             patch.object(agent, "_running", return_value=True), \
             patch.object(agent, "_check_displays", return_value=["card1 busy"]), \
             patch.object(AppliedState, "load", return_value=state), \
             patch.object(AppliedState, "save") as save, \
             patch.object(backend.Executor, "_run_action", fake_action), \
             patch.object(seats, "sync", fake_sync), \
             patch.object(subprocess, "run") as run:
            result = agent.execute("apply", {"layout": layout.to_dict()})
            self.assertFalse(result["ok"])
            self.assertIn("card1 busy", result["errors"])
            self.assertLess(events.index("stop_unit"), events.index("sync"))
            self.assertLess(events.index("sync"), events.index("start_unit"))
            save.assert_not_called()
            self.assertEqual(run.call_args.args[0], ["systemctl", "stop", "multiseat-seat1"])

    def test_apps_do_not_open_extra_pam_sessions(self):
        host = make_host()
        layout = make_layout()
        layout.seats[1].apps = ['printf "%s" "$HOME"']
        plan = build_plan(layout, host, user_exists=lambda _: True)
        app = next(a for a in plan.actions if a.data.get("seat_app"))
        argv = backend.action_commands(app, host)[0]
        self.assertNotIn("--property=PAMName=login", argv)
        self.assertIn("--expand-environment=no", argv)
        self.assertIn(handoff.WAIT_FOR_DISPLAY, argv)
        self.assertEqual(argv[-1], layout.seats[1].apps[0])
        subprocess.run(["/bin/sh", "-n"], input=handoff.WAIT_FOR_DISPLAY, text=True, check=True)

class GuestEnvironmentTests(unittest.TestCase):
    def test_guest_display_and_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("wayland-0", "wayland-2"):
                (root / name).touch()  # Simulate sockets without binding in restricted environments.
            manager = root / "systemctl"
            manager.write_text("#!/bin/sh\necho WAYLAND_DISPLAY=wayland-2\necho DISPLAY=:3\necho XAUTHORITY=/guest/auth\necho HOME=/wrong\n")
            manager.chmod(0o755)
            script = handoff.WAIT_FOR_DISPLAY.replace('/run/user/$(id -u)', tmp).replace('[ -S ', '[ -f ')
            result = subprocess.run(["/bin/sh", "-c", script, "app", "/usr/bin/env"],
                                    env=dict(PATH=f"{tmp}:/usr/bin", HOME=tmp, DISPLAY=":0",
                                             XDG_DATA_HOME="/wrong", XAUTHORITY="/wrong"),
                                    capture_output=True, text=True, timeout=3, check=True)
            env = dict(line.split("=", 1) for line in result.stdout.splitlines())
            self.assertEqual(env["WAYLAND_DISPLAY"], "wayland-2")
            self.assertEqual(env["DISPLAY"], ":3")
            self.assertEqual(env["XAUTHORITY"], "/guest/auth")
            self.assertEqual(env["XDG_DATA_HOME"], tmp + "/.local/share")
            self.assertEqual(env["PWD"], tmp)
            self.assertTrue(Path(env["TMPDIR"]).is_dir())
