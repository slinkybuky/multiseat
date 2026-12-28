import json
import subprocess
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from multiseat import agent, daemon, seats
from multiseat.gui.terminal import terminal_command
from multiseat.model import Layout, Seat


class Switching(unittest.TestCase):
    def _patch(self, context):
        self.addCleanup(context.stop)
        return context.start()

    def setUp(self):
        self.original_run = subprocess.run
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for module, key in ((daemon, "PENDING"), (daemon, "MARKER"), (seats, "RULES"), (seats, "STATE")):
            self._patch(patch.object(module, key, self.root / key))
        self.old = Layout.new("tester")
        self.new = self.old.copy()
        self.new.seats.append(Seat("seat1", "Seat 1"))
        self.payload = {"layout": self.new.to_dict()}
        self.run = self._patch(patch.object(daemon.subprocess, "run"))
        self.execute = self._patch(patch.object(agent, "execute", return_value={"ok": True}))
        self._patch(patch.object(daemon, "_previous", return_value=self.old))

    def test_confirm_saves_only_after_acceptance(self):
        self.assertTrue(daemon.handle("apply", self.payload)["ok"])
        self.assertIn("--on-active=60s", self.run.call_args.args[0])
        self.assertIn("--timer-property=AccuracySec=1s", self.run.call_args.args[0])
        self.assertEqual(json.loads(daemon.PENDING.read_text())["previous"], self.old.to_dict())
        self.assertFalse(any(c.args[0] == "save-layout" for c in self.execute.call_args_list))
        self.assertFalse(daemon.handle("apply", self.payload)["ok"])
        self.assertTrue(daemon.handle("confirm", {})["ok"])
        self.execute.assert_called_with("save-layout", self.payload)
        self.assertFalse(daemon.PENDING.exists())

    def test_timeout_restores_last_layout(self):
        daemon.handle("apply", self.payload)
        with patch.object(daemon.time, "time", return_value=10**11):
            self.assertFalse(daemon.handle("confirm", {})["ok"])
            self.assertTrue(daemon.revert()["ok"])
        self.execute.assert_called_with("save-layout", {"layout": self.old.to_dict()})
        self.assertFalse(daemon.PENDING.exists())

    def test_shared_failure_leaves_login_manager_running(self):
        self.new.seat("seat1").display_mode = "shared"
        self.execute.side_effect = [{"ok": True}, {"ok": False, "errors": ["no frame"]},
                                    {"ok": True}, {"ok": True}]
        result = daemon.handle("apply", {"layout": self.new.to_dict()})
        self.assertFalse(result["ok"])
        self.assertFalse(daemon.MARKER.exists())
        self.assertFalse(daemon.PENDING.exists())
        for call in self.run.call_args_list:
            if call.args[0][0] == "systemctl":
                self.assertNotIn(daemon.DM, call.args[0])

    def test_failed_timer_blocks_apply(self):
        self.run.side_effect = OSError("no timer")
        with self.assertRaises(OSError):
            daemon.handle("apply", self.payload)
        self.assertFalse(daemon.PENDING.exists())
        self.execute.assert_called_once_with("preview", self.payload)

    def test_failed_switch_rolls_back(self):
        self.execute.side_effect = [{"ok": True}, {"ok": False, "errors": ["busy"]},
                                    {"ok": True}, {"ok": True}]
        self.assertFalse(daemon.handle("apply", self.payload)["ok"])
        self.assertFalse(daemon.PENDING.exists())
        self.execute.assert_called_with("save-layout", {"layout": self.old.to_dict()})

    def test_stale_gpu_assignment_retried_and_checked(self):
        (self.root / "drm/card0").mkdir(parents=True)
        mapping = {'DEVPATH=="/devices/gpu/drm/*"': ("seat1", str(self.root))}
        seats.STATE.write_text(json.dumps(mapping))
        with patch.object(seats, "assignments", return_value=mapping), \
             patch.object(seats, "drm_owner", side_effect=["seat0", "seat1", "seat0", "seat0"]):
            self.assertTrue(seats.sync(self.new, run=self.run))
            self.assertTrue(any("--action=add" in c.args[0] for c in self.run.call_args_list))
            with self.assertRaisesRegex(RuntimeError, "still on seat0"):
                seats.sync(self.new, run=self.run)

    def test_terminal_uses_running_user(self):
        self.run.return_value.stdout = "User=guest1\nActiveState=active\n"
        with patch.dict(os.environ, XDG_SEAT="seat0"), \
             patch("multiseat.gui.terminal.shutil.which", return_value="/usr/bin/konsole"), \
             patch("multiseat.gui.terminal.pwd.getpwnam", return_value=SimpleNamespace(pw_uid=1010, pw_name="guest1", pw_dir="/home/guest1")):
            cmd = terminal_command("seat1")
            self.assertNotIn("$HOME", " ".join(cmd))
            with patch("multiseat.gui.terminal.WAIT_FOR_DISPLAY", 'printf %s "$HOME"'):
                probe = terminal_command("seat1")
            # Exercise the post-sudo command with a different caller home.
            with patch("subprocess.run", self.original_run):
                result = subprocess.run(probe[probe.index("/usr/bin/env"):],
                                        env={"HOME": "/home/owner"}, text=True,
                                        capture_output=True, check=True)
            self.assertEqual(result.stdout, "/home/guest1")
            self.assertIn("guest1", cmd)
            self.assertIn("HOME=/home/guest1", cmd)
            self.assertIn("-i", cmd)
            self.assertNotIn("WAYLAND_DISPLAY=wayland-0", cmd)
            self.assertIn("XDG_SEAT=seat1", cmd)
            self.run.return_value.stdout = "User=guest1\nActiveState=inactive\n"
            with self.assertRaisesRegex(ValueError, "not running"):
                terminal_command("seat1")

    def test_failed_shared_gpu_takeover_restores_display_manager(self):
        self.new.seat("seat0").managed = True
        self.payload["layout"] = self.new.to_dict()

        def execute(verb, payload):
            if verb == "apply":
                return {"ok": False, "errors": ["Lease manager exited"]}
            return {"ok": True}

        self.execute.side_effect = execute
        result = daemon.handle("takeover", self.payload)
        self.assertFalse(result["ok"])
        self.assertFalse(daemon.PENDING.exists())
        self.assertFalse(daemon.MARKER.exists())
        self.run.assert_any_call(["systemctl", "restart", daemon.DM], check=False)

    def test_leased_display_must_stay_running(self):
        seat = SimpleNamespace(managed=True, mode="lease", unit="multiseat-seat1",
                               seat_id="seat1", name="Guest", card="card1", connectors=[])
        plan = SimpleNamespace(seats={"seat1": seat})
        with patch.object(agent, "_running", return_value=False):
            self.assertIn("multiseat-dlm-card1 stopped", agent._check_displays(plan, {seat.unit})[0])
        with patch.object(agent, "_running", return_value=True), \
             patch.object(agent.subprocess, "check_output", return_value="123"), \
             patch.object(agent, "_has_card", return_value=True), \
             patch.object(agent.time, "monotonic", side_effect=[0, 1, 2, 4]), \
             patch.object(agent.time, "sleep") as sleep:
            self.assertEqual(agent._check_displays(plan, {seat.unit}), [])
            sleep.assert_called_once()

    def test_display_must_open_card(self):
        seat = SimpleNamespace(managed=True, mode="per_card", unit="multiseat-seat1",
                               seat_id="seat1", name="Guest", card="card0", connectors=[])
        with patch.object(agent, "_running", return_value=True), \
             patch.object(seats, "drm_owner", return_value="seat1"), \
             patch.object(agent.subprocess, "check_output", return_value="0"), \
             patch.object(agent.time, "monotonic", side_effect=[0, 10]):
            result = agent._check_displays(SimpleNamespace(seats={"seat1": seat}), set())
            self.assertIn("has not opened /dev/dri/card0", result[0])
