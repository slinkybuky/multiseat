"""Cross-distribution checks which don't move live input or displays."""
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from multiseat import backend, update
from multiseat.planner import build_plan
from tests.test_planner import make_host, make_layout, monitor

ROOT = Path(__file__).resolve().parents[1]


class PortabilityTests(unittest.TestCase):
    def test_unknown_main_desktop_uses_dedicated_guest(self):
        for desktop in ("XFCE", "Cinnamon", "custom-x11", "custom-wayland"):
            with self.subTest(desktop=desktop):
                host = make_host()
                host.desktop = desktop
                layout = make_layout()
                layout.seat("seat1").compositor = "auto"
                plan = build_plan(layout, host, user_exists=lambda _: True)
                self.assertTrue(plan.ok, plan.errors)
                self.assertFalse(plan.seats["seat0"].managed)
                self.assertEqual(plan.seats["seat1"].compositor, "weston")
                self.assertEqual(plan.seats["seat1"].mode, "per_card")
                self.assertNotIn("multiseat-seat0", plan.units())

    def test_reserve_real_main_card_when_boot_gpu_is_guest(self):
        layout = make_layout()
        layout.devices = [d for d in layout.devices if d.category != "monitor"]
        layout.devices.extend([monitor("seat1", "card0", "DP-1", "guest"),
                               monitor("seat0", "card1", "HDMI-A-1", "desktop")])
        plan = build_plan(layout, make_host(), user_exists=lambda _: True)
        self.assertTrue(plan.ok, plan.errors)
        self.assertEqual(plan.seats["seat0"].card, "card1")
        self.assertEqual(plan.seats["seat1"].card, "card0")
        layout.devices.append(monitor("seat0", "card0", "DP-2", "desktop2"))
        self.assertFalse(build_plan(layout, make_host(), user_exists=lambda _: True).ok)

    def test_legacy_systemd_preserves_shell_variables(self):
        args = ["systemd-run", "--expand-environment=no", "--", "/bin/sh", "-c", "echo ${HOME} $$"]
        with patch.object(backend.subprocess, "check_output", return_value="--collect"):
            self.assertEqual(backend.compatible_command(args),
                             ["systemd-run", "--", "/bin/sh", "-c", "echo $${HOME} $$$$"])
        with patch.object(backend.subprocess, "check_output", return_value="--expand-environment="):
            self.assertEqual(backend.compatible_command(args), args)

    def test_non_arch_update_requires_standalone_marker(self):
        with patch.object(update.subprocess, "run", side_effect=FileNotFoundError):
            for marked in (True, False):
                with patch.object(Path, "is_file", return_value=marked):
                    self.assertEqual(update.package_managed(), not marked)

    def test_dependency_commands_without_real_package_installation(self):
        for manager, qt in (("apt-get", "python3-pyqt6"), ("dnf", "python3-qt6"),
                            ("zypper", "python3-PyQt6"), ("system", "")):
            script = """
                source packaging/platform.sh
                SRC=/nonexistent
                guest_launcher() { return 1; }
                apt-get() { echo apt-get "$@"; }
                dnf() { echo dnf "$@"; }
                zypper() { echo zypper "$@"; }
                install_portable_deps "$1"
            """
            out = subprocess.check_output(["bash", "-eu", "-c", script, "test", manager],
                                          cwd=ROOT, text=True)
            if qt:
                self.assertTrue(out.startswith(manager))
                self.assertIn(qt, out)
                self.assertIn("weston", out)
            else:
                self.assertEqual(out, "")
