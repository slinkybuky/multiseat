"""Test normal-login integration without modifying systemd or a real session."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from multiseat import host

ROOT = Path(__file__).resolve().parents[1]


class PlasmaIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dropin = self.root / "etc/systemd/user/plasma-kwin_wayland.service.d/90-multiseat.conf"
        self.entry = self.root / "usr/share/wayland-sessions/plasma-multiseat.desktop"

    def integrate(self, operation, check=True):
        return subprocess.run(["bash", "-eu", "-c",
                               'source native/integration.sh; plasma_integration "$1" "$2" native',
                               "test", self.root, operation], cwd=ROOT, capture_output=True, check=check)

    def test_upgrade_and_uninstall_preserve_stock_and_other_overrides(self):
        self.entry.parent.mkdir(parents=True)
        stock = self.entry.with_name("plasma.desktop")
        stock.write_text("Exec=startplasma-wayland")
        self.entry.write_text("Exec=/opt/multiseat/native/session")
        self.dropin.parent.mkdir(parents=True)
        custom = self.dropin.with_name("custom.conf")
        custom.write_text("other")
        self.integrate("enable")
        self.integrate("enable")
        self.assertFalse(self.entry.exists())
        self.assertIn("EnvironmentFile=-/opt/multiseat/native/launcher.env", self.dropin.read_text())
        self.integrate("disable")
        self.assertFalse(self.dropin.exists())
        self.assertEqual(custom.read_text(), "other")
        self.assertEqual(stock.read_text(), "Exec=startplasma-wayland")

    def test_preserve_foreign_override(self):
        self.dropin.parent.mkdir(parents=True)
        self.dropin.write_text("unrelated")
        for op in ("enable", "disable"):
            self.assertNotEqual(self.integrate(op, check=False).returncode, 0)
            self.assertEqual(self.dropin.read_text(), "unrelated")

    def test_wrapper_uses_stock_on_crash_update_or_user_opt_out(self):
        base = self.root
        (base / "bin").mkdir()
        for path, label in [(base / "bin/kwin_wayland", "private"), (base / "stock", "stock")]:
            path.write_text(f'#!/bin/sh\necho "{label} $*"\n')
            path.chmod(0o755)
        script = (ROOT / "native/kwin_wayland").read_text().replace(
            "base=/opt/multiseat/native", f"base={base}").replace(
            "stock=/usr/bin/kwin_wayland", f"stock={base}/stock").replace("id -nG", "echo multiseat")
        sums = base / "stock.sha256"
        sums.write_bytes(subprocess.check_output(["sha256sum", base / "stock"]))

        def launch(**env):
            return subprocess.run(["sh", "-c", script, "test", "--socket", "guest"],
                                  env={"HOME": str(base), **env}, capture_output=True, text=True)

        self.assertEqual(launch().stdout.strip(), "private --socket guest")
        self.assertEqual(launch(KWIN_RESTART_COUNT="1").stdout.strip(), "stock --socket guest")
        self.assertEqual(launch(XDG_SEAT="seat1").stdout.strip(), "stock --socket guest")
        bypass = base / ".config/multiseat/stock-kwin"
        bypass.parent.mkdir(parents=True)
        bypass.touch()
        self.assertEqual(launch().stdout.strip(), "stock --socket guest")
        bypass.unlink()
        sums.write_text("outdated")
        self.assertEqual(launch().stdout.strip(), "stock --socket guest")
        self.assertNotEqual(launch(MULTISEAT_LEASE="seat1").returncode, 0)

    def test_no_sharing_on_x11_even_when_installed(self):
        (self.root / "broker").touch(mode=0o755)
        (self.root / "launcher.env").touch()
        with patch.object(host.socket, "socket") as sock:
            self.assertFalse(host.active_kwin(lambda argv: "x11" if argv[-1] == "Type" else "3", self.root))
            sock.assert_not_called()

    def test_distro_family_takes_precedence_over_other_managers(self):
        for family, expected in (("arch", "pacman"), ("debian", "apt-get"),
                                 ("fedora", "dnf"), ("suse", "zypper")):
            release = self.root / "os-release"
            release.write_text(f'ID=derivative\nID_LIKE="{family} linux"\n')
            result = subprocess.check_output(["bash", "-eu", "-c", """
                source packaging/platform.sh
                apt-get() { :; }
                dnf() { :; }
                zypper() { :; }
                pacman() { :; }
                platform_manager "$1"
            """, "test", release], cwd=ROOT, text=True)
            self.assertEqual(result.strip(), expected)

    def test_installed_desktop_needs_no_extra_compositor(self):
        cmd = """
            source packaging/platform.sh
            SRC=/nonexistent
            startplasma-wayland() { :; }
            apt-get() { echo "$@"; }
            install_portable_deps apt-get
        """
        result = subprocess.check_output(["bash", "-eu", "-c", cmd], cwd=ROOT, text=True)
        self.assertNotIn("weston", result)
        self.assertNotIn("labwc", result)

    def test_guest_lease_survives_system_dropin_and_is_verified(self):
        script = (ROOT / "native/session").read_text().replace(
            "base=/opt/multiseat/native", f"base={self.root}").replace(
            "/usr/bin/kwriteconfig6", "true").replace("/usr/bin/startplasma-wayland", "echo launched")
        (self.root / "stock.sha256").write_bytes(subprocess.check_output(["sha256sum", "/bin/sh"]))
        ctl = self.root / "systemctl"
        ctl.write_text("""#!/bin/sh
case "$2" in
    is-active) exit 3 ;;
    show)
        dir=$XDG_RUNTIME_DIR/systemd/user/plasma-kwin_wayland.service.d
        for file in "$dir"/*.conf; do
            [ -f "$GLOBAL/${file##*/}" ] && continue
            [ "$BLOCK" = 1 ] || sed -n 's/^Environment=//p' "$file" | tr '\\n' ' '
        done ;;
esac
""")
        ctl.chmod(0o755)
        for blocked in (False, True):
            result = subprocess.run(["bash", "-c", script, "guest", "seat1", "card1"],
                                    env={"PATH": f"{self.root}:/usr/bin:/bin", "GLOBAL": str(ROOT / "native"),
                                         "XDG_RUNTIME_DIR": str(self.root), "BLOCK": str(int(blocked))},
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode == 0, not blocked, result.stderr)
            self.assertEqual("launched" in result.stdout, not blocked)
            self.assertFalse(list(self.root.glob("systemd/user/*/*.conf")))


class UpgradeAndGuestTests(unittest.TestCase):
    def test_failed_rebuild_preserves_existing_integration(self):
        with tempfile.TemporaryDirectory() as folder:
            native = Path(folder) / "native"
            native.mkdir()
            def allowed(dedicated):
                return subprocess.run(["bash", "-c", 'source native/integration.sh; can_replace_integration "$1" "$2"',
                                       "test", folder, str(dedicated)], cwd=ROOT).returncode == 0
            self.assertTrue(allowed(0))
            (native / "launcher.env").touch()
            self.assertFalse(allowed(0))
            self.assertTrue(allowed(1))

    def test_guest_browser_actions_preserve_arguments(self):
        with tempfile.TemporaryDirectory() as folder:
            apps = Path(folder) / "applications"
            apps.mkdir()
            chrome = apps / "google-chrome.desktop"
            original = "Exec=/usr/bin/google-chrome-stable %U\nExec=/usr/bin/google-chrome-stable --incognito\n"
            chrome.write_text(original)
            (apps / "opera-gx.desktop").write_text("Exec=opera-gx %U\n")
            script = """
                source native/guest-browsers.sh
                XDG_RUNTIME_DIR=$1
                XDG_DATA_DIRS=$1
                Xwayland() { :; }
                guest_browsers "$2"
                echo "${XDG_DATA_DIRS%%:*}"
            """
            def layer(driver):
                return Path(subprocess.check_output(["bash", "-eu", "-c", script, "test", folder, driver],
                                                    cwd=ROOT, text=True).strip()) / "applications"
            self.assertEqual(layer("amdgpu"), apps)
            overrides = layer("nvidia")
            self.assertEqual((overrides / chrome.name).read_text(), original.replace("stable ", "stable --ozone-platform=x11 "))
            self.assertEqual((overrides / "opera-gx.desktop").read_text(), "Exec=opera-gx --ozone-platform=x11 %U\n")
            self.assertEqual(chrome.read_text(), original)
            chrome.write_text("Exec=google-chrome --ozone-platform=wayland %U\n")
            self.assertFalse((layer("nvidia") / chrome.name).exists())
