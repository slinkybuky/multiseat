import io
import os
import tempfile
from pathlib import Path
import hashlib
import unittest
from unittest.mock import Mock, patch

from multiseat import update


class ReleaseTests(unittest.TestCase):
    def verify(self, digest=None, legacy=False):
        assets = [dict(name=update.NAME, browser_download_url="setup", digest=digest)]
        data = {"setup": b"installer"}
        if legacy:
            assets.append(dict(name="SHA256SUMS", browser_download_url="sums"))
            data["sums"] = (self.digest + "  multiseat-setup\n").encode()
        reply = io.BytesIO(data["setup"])
        reply.headers = {}
        with patch.object(update.urllib.request, "urlopen", return_value=reply), \
                patch.object(update, "_get", side_effect=data.__getitem__), \
                patch.object(update.subprocess, "call", return_value=0) as run:
            result = update.run_release({"assets": assets}, "--this-version")
            self.assertEqual(run.called, result == 0)
            return result

    digest = hashlib.sha256(b"installer").hexdigest()

    def test_installer_only(self):
        self.assertEqual(self.verify("sha256:" + self.digest), 0)

    def test_old_release(self):
        self.assertEqual(self.verify(legacy=True), 0)

    def test_invalid_or_missing_digest(self):
        self.assertEqual(self.verify("sha256:bad", legacy=True), 1)
        self.assertEqual(self.verify(), 1)


class ReplacementTests(unittest.TestCase):
    def setUp(self):

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "renamed-setup"
        self.path.write_bytes(b"old")
        self.path.chmod(0o750)
        self.data = b"x" * 300000
        self.asset = dict(name=update.NAME, browser_download_url="setup",
                          digest="sha256:" + hashlib.sha256(self.data).hexdigest())
        self.release = dict(assets=[self.asset], tag_name="v9.0.0")
        reply = io.BytesIO(self.data)
        reply.headers = {"Content-Length": str(len(self.data))}
        for context in (patch.object(update.sys, "frozen", True, create=True),
                        patch.object(update.sys, "executable", str(self.path)),
                        patch.object(update.urllib.request, "urlopen", return_value=reply)):
            context.start()
            self.addCleanup(context.stop)

    def test_progress_before_replacement(self):
        samples = []

        def progress(done, total):
            self.assertEqual(self.path.read_bytes(), b"old")
            samples.append((done, total))

        self.assertEqual(update.replace_installer(self.release, progress), str(self.path))
        self.assertGreater(len(samples), 1)
        self.assertEqual(samples[-1], (len(self.data), len(self.data)))
        self.assertEqual(self.path.read_bytes(), self.data)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o750)

    def test_bad_checksum_keeps_original(self):
        self.asset["digest"] = "sha256:bad"
        with self.assertRaises(ValueError):
            update.replace_installer(self.release)
        self.assertEqual(self.path.read_bytes(), b"old")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_graphical_handoff(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from multiseat import setup_gui
        except ImportError as error:
            self.skipTest(str(error))
        app = setup_gui.QApplication.instance() or setup_gui.QApplication([])
        with patch.object(setup_gui, "launch", return_value=0) as launch:
            self.assertEqual(setup_gui.update_installer(self.release), 0)
            launch.assert_called_once_with(str(self.path), "--this-version")
        self.assertEqual(self.path.read_bytes(), self.data)


class AppUpdateTests(unittest.TestCase):
    def test_manual_download_launch_and_cleanup(self):
        data = b"test installer"
        release = {"tag_name": "v2.0.0", "assets": [{
            "name": update.NAME, "browser_download_url": "setup",
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        }]}
        reply = io.BytesIO(data)
        reply.headers = {"Content-Length": str(len(data))}
        progress = []
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(update, "cache_home", return_value=Path(folder)), \
                patch.object(update, "__version__", "1.0.0"), \
                patch.object(update, "latest", return_value=release), \
                patch.object(update.subprocess, "run", return_value=Mock(returncode=1, stdout="")), \
                patch.object(update.urllib.request, "urlopen", return_value=reply), \
                patch.object(update.subprocess, "Popen") as launch:
            path = update.check_and_download(lambda done, total: progress.append((done, total)))
            self.assertEqual(path, Path(folder) / "multiseat/updates/multiseat-setup")
            self.assertEqual(path.read_bytes(), data)
            self.assertEqual(progress[-1], (len(data), len(data)))
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            update.open_installer(path)
            self.assertEqual(launch.call_args.args[0], [str(path), "--this-version"])
            self.assertTrue(launch.call_args.kwargs["start_new_session"])
            self.assertEqual(launch.call_args.kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")
            other = path.with_name("other")
            other.touch()
            update.cleanup_installer()
            update.cleanup_installer()
            self.assertFalse(path.exists())
            self.assertTrue(other.exists())

    def test_no_update_skips_download(self):
        with patch.object(update, "latest", return_value={"tag_name": update.__version__}), \
                patch.object(update, "download") as download:
            self.assertIsNone(update.check_and_download())
            download.assert_not_called()

    def test_timer_control(self):
        with patch.object(update.subprocess, "run") as run:
            run.return_value.returncode = 0
            for enabled, action in [(True, "enable"), (False, "disable")]:
                run.return_value.stdout = action + "d\n"
                self.assertEqual(update.set_timer(enabled), enabled)
                self.assertEqual(run.call_args_list[-2].args[0],
                                 ["pkexec", "/usr/bin/systemctl", action, "--now", update.TIMER])
            run.return_value.returncode = 126
            run.return_value.stderr = ""
            with self.assertRaises(RuntimeError):
                update.set_timer(True)


class UpgradeSafetyTests(unittest.TestCase):
    def test_development_build_does_not_downgrade(self):
        with patch.object(update, "__version__", "0.5.15-dev"):
            self.assertFalse(update.eligible({"tag_name": "v0.5.14"}))
            self.assertTrue(update.eligible({"tag_name": "v0.5.15"}))
            self.assertFalse(update.eligible({"tag_name": "v0.6.0", "prerelease": True}))
            self.assertFalse(update.eligible({"tag_name": "v0.6.0", "draft": True}))

    def test_active_seat_blocks_manual_install_but_allows_check(self):
        with patch.object(update, "__version__", "1.0.0"), \
                patch.object(update, "latest", return_value={"tag_name": "v2.0.0"}), \
                patch.object(update, "busy", return_value=True), \
                patch.object(update, "package_managed", return_value=False), \
                patch.object(update, "download") as download:
            release = update.available_update()
            self.assertTrue(release)
            with self.assertRaisesRegex(RuntimeError, "Stop extra seats"):
                update.check_and_download(release=release)
            download.assert_not_called()
