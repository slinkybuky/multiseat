import io
import os
import tempfile
from pathlib import Path
import hashlib
import unittest
from unittest.mock import patch

from multiseat import update


class ReleaseTests(unittest.TestCase):
    def verify(self, digest=None, legacy=False):
        assets = [dict(name=update.NAME, browser_download_url="setup", digest=digest)]
        data = {"setup": b"installer"}
        if legacy:
            assets.append(dict(name="SHA256SUMS", browser_download_url="sums"))
            data["sums"] = (self.digest + "  multiseat-setup\n").encode()
        with patch.object(update, "_get", side_effect=data.__getitem__), \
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
