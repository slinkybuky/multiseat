"""Guest desktop selection, login policy and compositor verification."""
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from multiseat import agent, backend, handoff
from multiseat.desktops import GUEST_CONFIG, PLASMA_POLICY
from multiseat.host import detect
from multiseat.model import Layout
from multiseat.planner import Action, Plan, build_plan, choose_compositor
from tests.test_planner import make_host, make_layout


class GuestTests(unittest.TestCase):
    def setUp(self):
        self.host = make_host()
        self.host.desktop = "KDE"
        self.host.tools["plasma"] = "/usr/bin/startplasma-wayland"
        self.layout = make_layout()
        self.guest = self.layout.seat("seat1")
        self.guest.compositor = "auto"

    def test_seat0_logind_wins_over_local_desktop(self):
        def run(argv):
            if argv == ["loginctl", "show-seat", "seat0", "-p", "ActiveSession", "--value"]:
                return "25\n"
            if argv == ["loginctl", "show-session", "25", "--value", "-p", "Type"]:
                return "x11\n"
            self.assertEqual(argv, ["loginctl", "show-session", "25", "-p", "Desktop", "--value"])
            return "KDE\n"

        with patch.dict(os.environ, XDG_SEAT="seat1", XDG_CURRENT_DESKTOP="sway"):
            host = detect(which={"loginctl": "/usr/bin/loginctl",
                                 "startplasma-wayland": "/usr/bin/startplasma-wayland"}.get,
                          run=run, drm_root=Path("/nonexistent"))
        self.assertEqual(host.desktop, "KDE")
        self.assertEqual(host.compositors, ["plasma"])
        self.assertFalse(host.lease_capable.get("plasma"))

    def test_desktop_fallback_and_overrides(self):
        self.host.desktop = ""
        self.layout.desktop_hint = "plasma"
        plan = build_plan(self.layout.copy(), self.host)
        self.assertEqual(plan.seats["seat1"].compositor, "plasma")
        self.host.desktop = "GNOME"
        self.host.tools["gnome"] = "/usr/bin/gnome-session"
        self.assertEqual(choose_compositor(self.guest, self.host, "per_card"), "gnome")
        self.host.desktop = "KDE"
        self.assertEqual(choose_compositor(self.guest, self.host, "lease"), "weston")
        self.guest.compositor = "weston"
        self.assertEqual(choose_compositor(self.guest, self.host, "per_card"), "weston")
        self.guest.compositor = "auto"
        self.host.desktop = "/tmp/untrusted"
        self.assertEqual(choose_compositor(self.guest, self.host, "per_card"), "weston")

    def test_dedicated_nvidia_guest_does_not_require_host_integration(self):
        for distro, manager in (("arch", "pacman"), ("debian", "apt-get"),
                                ("fedora", "dnf"), ("opensuse", "zypper")):
            self.host.distro_id = distro
            self.host.package_manager = manager
            for desktop in ("KDE", "GNOME", "Hyprland", "niri", "XFCE", "unknown"):
                with self.subTest(distro=distro, desktop=desktop):
                    self.host.desktop = desktop
                    plan = build_plan(self.layout.copy(), self.host)
                    self.assertTrue(plan.ok, plan.errors)
                    self.assertFalse(plan.seats["seat0"].managed)
                    self.assertEqual(plan.seats["seat1"].card, "card1")
                    self.assertEqual(plan.seats["seat1"].mode, "per_card")
                    self.assertFalse(any(a.data.get("native_display") for a in plan.actions))

    def test_guest_auto_login_and_policy(self):
        self.guest.account_name = "root"
        plan = build_plan(self.layout, self.host)
        self.assertTrue(plan.ok, plan.errors)
        main, guest = plan.seats["seat0"], plan.seats["seat1"]
        self.assertFalse(main.managed)
        self.assertEqual(main.env, {})
        self.assertEqual(guest.argv, ["startplasma-wayland"])
        self.assertEqual(guest.account, "multiseat-seat1")
        self.assertEqual(guest.env["KWIN_DRM_DEVICES"], "/dev/dri/card1")
        self.assertEqual(guest.env["XDG_CONFIG_DIRS"], GUEST_CONFIG + ":/etc/xdg")
        unit = next(a for a in plan.actions if a.kind == "start_unit")
        argv = backend.action_commands(unit, self.host)[0]
        for arg in ("--uid=multiseat-seat1", "--property=PAMName=login", "--property=Restart=always",
                    "--setenv=MULTISEAT_GUEST_DESKTOP=plasma", handoff.ACTIVATE):
            self.assertIn(arg, argv)
        policies = {a.data["path"]: a.data["content"] for a in plan.actions
                    if a.kind == "write_file" and a.scope == "seat1"}
        self.assertIn("logout=false", policies[GUEST_CONFIG + "/kdeglobals"])
        self.assertIn("Autolock=false", policies[GUEST_CONFIG + "/kscreenlockerrc"])

    def test_migrate_saved_accounts_only_on_extra_seats(self):
        layout = self.layout.to_dict()
        layout["seats"][1].update(managed=False, account_name="tester", account_mode="existing_account")
        restored = Layout.from_dict(layout)
        self.assertEqual(restored.seats[0], self.layout.seats[0])
        self.assertEqual(restored.seats[1], self.guest)
        self.guest.account_mode = "existing_account"
        self.guest.account_name = "tester"
        self.assertFalse(build_plan(self.layout, self.host, user_exists=lambda _: True).ok)

    def test_existing_real_account_blocks_reset_and_start(self):
        user = "multiseat-seat1"
        plan = Plan(mode="per_card", actions=[
            Action("a", "ensure_user", "seat1", "ensure",
                   {"user": user, "home": "/run/multiseat/guests/" + user, "temporary": True}, False),
            Action("b", "reset_home", "seat1", "reset", {"user": user, "home": "/unused"}, False),
            Action("c", "start_unit", "seat1", "start", {"unit": user}, False),
        ])
        with patch.object(backend.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=1011, pw_dir="/home/tester")), \
             patch.object(backend.Executor, "_run") as run:
            result = backend.Executor(self.host).apply(plan, persist=False)
            self.assertIn("Refusing to reuse", result.errors[0])
            run.assert_not_called()

    def test_verify_real_guest_kwin_on_right_card(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(agent.pwd, "getpwnam") as user, \
             patch.object(agent, "_has_card", return_value=True) as check:
            proc = Path(tmp)
            user.return_value.pw_uid = os.getuid()
            for pid, name in [("100", "startplasma-way"), ("101", "kwin_wayland")]:
                (proc / pid).mkdir()
                (proc / pid / "comm").write_text(name + "\n")
            self.assertEqual(agent._desktop_pid("guest", "plasma", "/dev/dri/card1", proc), "101")
            check.assert_called_once_with("101", "/dev/dri/card1")
            user.return_value.pw_uid += 1
            self.assertFalse(agent._desktop_pid("guest", "plasma", "/dev/dri/card1", proc))

    def test_plasma_session_bootstrap(self):
        plan = build_plan(self.layout, self.host)
        unit = next(a for a in plan.actions if a.kind == "start_unit")
        argv = backend.action_commands(unit, self.host)[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.mknod(root / "bus", stat.S_IFSOCK | 0o600)
            scripts = {
                "loginctl": 'case "$4" in Seat) echo seat1 ;; Active) echo yes ;; *) exit 2 ;; esac',
                "dbus-update-activation-environment": 'echo "$@" > "$HOME/imported"',
                "startplasma-wayland": 'echo "$PWD $DBUS_SESSION_BUS_ADDRESS $KWIN_DRM_DEVICES"',
            }
            for name, script in scripts.items():
                (root / name).write_text("#!/bin/sh\n" + script + "\n")
                (root / name).chmod(0o755)
            env = dict(unit.data["env"], XDG_RUNTIME_DIR=tmp, HOME=tmp, XDG_SESSION_ID="30",
                       PATH=tmp + ":/usr/bin")
            out = subprocess.check_output(argv[argv.index("--") + 1:], env=env, text=True)
            self.assertEqual(out.strip(), f"{tmp} unix:path={tmp}/bus /dev/dri/card1")
            imported = (root / "imported").read_text().split()
            for var in ("--systemd", "XDG_SEAT", "KWIN_DRM_DEVICES", "XDG_CONFIG_DIRS"):
                self.assertIn(var, imported)

    def test_secondary_wayland_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.mknod(tmp + "/wayland-1", stat.S_IFSOCK | 0o600)
            command = handoff.FIND_DISPLAY + '\nprintf "%s" "$WAYLAND_DISPLAY"'
            self.assertEqual(subprocess.check_output(["/bin/sh", "-c", command],
                             env={"XDG_RUNTIME_DIR": tmp}, text=True), "wayland-1")

    @unittest.skipUnless(shutil.which("kreadconfig6"), "KDE tools unavailable")
    def test_kde_guest_cannot_override_logout_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "user"
            config.mkdir()
            (config / "kdeglobals").write_text("[KDE Action Restrictions]\nlogout=true\n")
            (Path(tmp) / "kdeglobals").write_text(PLASMA_POLICY["kdeglobals"])
            out = subprocess.check_output(["kreadconfig6", "--file", "kdeglobals", "--group",
                                           "KDE Action Restrictions", "--key", "logout", "--default", "true"],
                                          env=dict(os.environ, XDG_CONFIG_DIRS=tmp, XDG_CONFIG_HOME=str(config)),
                                          text=True)
            self.assertEqual(out.strip(), "false")
