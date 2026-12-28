"""The main desktop retains GPU ownership through every shared-seat change."""
import unittest
import tempfile
import getpass
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch

from multiseat import agent, backend, gpu, seats
from multiseat.model import Layout
from multiseat.planner import build_plan, filter_plan, state_from_plan
from tests.test_planner import make_layout, make_host, monitor, input_device


class SharedTests(unittest.TestCase):
    def setUp(self):
        self.host = make_host()
        self.host.desktop = "KDE"
        self.host.tools.update(plasma="/usr/bin/startplasma-wayland",
                               **{"native-kwin": "/opt/multiseat/native/broker"})
        self.host.cards[0] = replace(self.host.cards[0], connected=())
        self.host.cards[1] = replace(self.host.cards[1], connected=("card1-DP-3", "card1-HDMI-A-1"))
        self.layout = make_layout()
        self.layout.devices += [monitor("seat0", "card1", "DP-3", "main"), input_device("seat0", "main")]
        self.layout.seat("seat1").compositor = "auto"
        gpu.configure(self.layout, self.host.cards)

    def plan(self):
        return build_plan(self.layout, self.host, user_exists=lambda _: True)

    def test_nvidia_native_sharing_with_and_without_second_gpu(self):
        self.assertEqual(self.host.cards[1].driver, "nvidia")
        for connected in ((), ("card0-DP-1",)):
            self.host.cards[0] = replace(self.host.cards[0], connected=connected)
            self.assertTrue(self.host.sharing_ready())
            plan = self.plan()
            self.assertTrue(plan.ok, plan.errors)
            self.assertTrue(any(action.data.get("native_display") for action in plan.actions))

    def test_wait_for_guest_shell_and_removal_of_splash(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            shell, splash = proc / "12", proc / "13"
            shell.mkdir()
            splash.mkdir()
            account = getpass.getuser()
            (shell / "comm").write_text("kwin_wayland")
            self.assertFalse(agent._plasma_ready(account, proc))
            (shell / "comm").write_text("plasmashell")
            (splash / "comm").write_text("ksplashqml")
            self.assertFalse(agent._plasma_ready(account, proc))
            (splash / "comm").unlink()
            self.assertTrue(agent._plasma_ready(account, proc))

    def test_native_plasma_uses_a_connector_and_never_a_window(self):
        plan = self.plan()
        self.assertTrue(plan.ok, plan.errors)
        guest = plan.seats["seat1"]
        self.assertEqual(guest.mode, "native")
        self.assertEqual(guest.compositor, "plasma")
        self.assertEqual(guest.argv, ["/opt/multiseat/native/session", "seat1", "card1"])
        self.assertFalse(guest.apps)
        self.assertNotIn("WLR_BACKENDS", guest.env)
        self.assertFalse(plan.seats["seat0"].managed)
        self.assertNotIn("drm", seats.rules_text(seats.assignments(self.layout)))
        units = [a for a in plan.actions if a.kind == "start_unit"]
        broker, session = units
        self.assertTrue(broker.data["native_display"])
        self.assertEqual(broker.data["argv"][-3:], ["card1", "DP-3", "HDMI-A-1"])
        self.assertEqual(session.data["after"], broker.data["unit"])
        self.assertEqual(session.data["env"]["MULTISEAT_GUEST_DESKTOP"], "plasma")
        self.assertFalse(filter_plan(plan, state_from_plan(plan)).units())

    def test_missing_native_build_does_not_launch_labwc(self):
        del self.host.tools["native-kwin"]
        plan = self.plan()
        self.assertFalse(plan.ok)
        self.assertFalse(any(a.data.get("shared_display") for a in plan.actions))

    def test_native_probe_failure_does_not_switch_input_or_start_guest(self):
        with patch.object(agent, "detect", return_value=self.host), \
             patch.object(agent.os, "geteuid", return_value=0), \
             patch.object(agent.AppliedState, "load", return_value=agent.AppliedState()), \
             patch.object(agent.subprocess, "run") as run, patch.object(seats, "sync") as sync:
            run.return_value.returncode = 1
            run.return_value.stderr = "Log back into Plasma Wayland"
            result = agent.execute("apply", {"layout": self.layout.to_dict()})
        self.assertFalse(result["ok"])
        self.assertIn("Plasma Wayland", result["errors"][0])
        sync.assert_not_called()
        self.assertEqual(run.call_args.args[0][:2], ["/opt/multiseat/native/broker", "--probe"])

    def test_main_gpu_is_not_reassigned(self):
        plan = self.plan()
        self.assertTrue(plan.ok, plan.errors)
        self.assertFalse(plan.seats["seat0"].managed)
        guest = plan.seats["seat1"]
        self.assertEqual(guest.mode, "native")
        self.assertNotIn("WLR_BACKENDS", guest.env)
        self.assertEqual(guest.compositor, "plasma")
        self.assertNotIn("DRM_LEASE", guest.env)
        self.assertNotIn("drm", seats.rules_text(seats.assignments(self.layout)))
        self.assertFalse(any("dlm" in unit or "seat0" in unit for unit in plan.units()))
        relay = next(a for a in plan.actions if a.data.get("native_display"))
        cmd = backend.action_commands(relay, self.host)[0]
        self.assertEqual(cmd[-6:], ["tester", "multiseat-seat1", "seat1", "card1", "DP-3", "HDMI-A-1"])
        self.assertIn("--property=Type=notify", cmd)
        self.assertIn("--property=TimeoutStartSec=12s", cmd)

    def test_previous_takeover_migrates(self):
        for seat in self.layout.seats:
            seat.managed = True
            seat.display_mode = "lease"
        self.layout = Layout.from_dict(self.layout.to_dict())
        self.assertFalse(self.layout.seat("seat0").managed)
        self.assertEqual(self.plan().seats["seat1"].mode, "native")

    def test_inherited_lease_layout_cannot_take_over_desktop(self):
        self.layout.mode = "lease"
        for seat in self.layout.seats:
            seat.managed = True
            seat.display_mode = "inherit"
        self.layout = Layout.from_dict(self.layout.to_dict())
        self.assertFalse(self.layout.seat("seat0").managed)
        self.assertEqual(self.plan().mode, "native")

    def test_output_swap_restarts_only_the_guest(self):
        state = state_from_plan(self.plan())
        for device in self.layout.devices:
            if device.category == "monitor":
                device.seat_id = "seat0" if device.seat_id == "seat1" else "seat1"
        moved = filter_plan(self.plan(), state)
        self.assertEqual(moved.units(), ["multiseat-seat1-display", "multiseat-seat1"])
        self.assertFalse(any(a.scope == "seat0" for a in moved.actions if a.kind == "stop_unit"))
        self.assertEqual(next(a for a in moved.actions if a.kind == "start_unit").data["argv"][-1], "DP-3")

    def test_input_only_move_does_not_restart_presenter(self):
        state = state_from_plan(self.plan())
        self.layout.devices.append(input_device("seat1", "second"))
        self.assertFalse(filter_plan(self.plan(), state).units())

    def test_cannot_cover_last_main_display(self):
        self.layout.devices = [d for d in self.layout.devices if d.seat_id != "seat0"]
        gpu.configure(self.layout, self.host.cards)
        self.assertFalse(self.plan().ok)

    def test_missing_helper_does_not_fall_back_to_takeover(self):
        self.host.tools.pop("native-kwin")
        self.assertFalse(self.plan().ok)
        self.assertFalse(self.layout.seat("seat0").managed)

    def test_unsupported_host_does_not_move_input(self):
        self.host.desktop = "GNOME"
        self.host.tools.update(labwc="/usr/bin/labwc", weston="/usr/bin/weston")
        self.layout.desktop_hint = "plasma"
        with patch.object(agent, "detect", return_value=self.host), \
             patch.object(agent.os, "geteuid", return_value=0), \
             patch.object(agent.AppliedState, "load", return_value=agent.AppliedState()), \
             patch.object(agent.subprocess, "run") as run, patch.object(seats, "sync") as sync:
            result = agent.execute("apply", {"layout": self.layout.to_dict()})
        self.assertFalse(result["ok"])
        self.assertIn("separate GPU", result["errors"][0])
        sync.assert_not_called()
        run.assert_not_called()
