import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multiseat import update


class AutoUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.release = {
            "tag_name": "v1.2.3",
            "assets": [{"name": update.NAME,
                        "browser_download_url": f"https://github.com/{update.REPO}/releases/download/v1.2.3/{update.NAME}",
                        "digest": "sha256:" + hashlib.sha256(b"binary").hexdigest()}],
        }
        def mock(target, **kwargs):
            ctx = patch(target, **kwargs)
            self.addCleanup(ctx.stop)
            return ctx.start()
        mock("multiseat.update.__version__", new="1.2.2")
        mock("multiseat.update.os.geteuid", return_value=0)
        self.pacman = mock("multiseat.update.subprocess.run")
        self.pacman.return_value.returncode = 1
        self.busy = mock("multiseat.update.busy", return_value=False)
        self.latest = mock("multiseat.update.latest", return_value=self.release)
        reply = io.BytesIO(b"binary")
        reply.headers = {}
        self.get = mock("multiseat.update.urllib.request.urlopen", return_value=reply)
        self.install = mock("multiseat.update.subprocess.call", return_value=0)
        real_open = open
        def local(path, *args, **kw):
            if path == "/run/multiseat-update.lock":
                path = Path(temp.name) / "lock"
            return real_open(path, *args, **kw)
        mock("multiseat.update.open", create=True, side_effect=local)

    def test_verified_update(self):
        self.assertEqual(update.automatic(), 0)
        self.assertEqual(self.install.call_args.args[0][1:], ["--cli", "--this-version", "--automatic"])

    def test_aur(self):
        self.pacman.return_value.returncode = 0
        update.automatic()
        self.latest.assert_not_called()

    def test_active_seats(self):
        self.busy.return_value = True
        update.automatic()
        self.latest.assert_not_called()

    def test_pending_during_download(self):
        self.busy.side_effect = [False, False, True]
        update.automatic()
        self.install.assert_not_called()

    def test_old_or_unstable(self):
        for tag in ("v1.2.2", "v1.1.1", "v1.3.0-dev"):
            self.release["tag_name"] = tag
            self.assertEqual(update.automatic(), 0)
        self.get.assert_not_called()

    def test_invalid_asset(self):
        asset = self.release["assets"][0]
        asset["digest"] = "sha256:bad"
        self.assertEqual(update.automatic(), 1)
        asset["browser_download_url"] = "https://example.org/other"
        self.assertEqual(update.automatic(), 1)
        self.get.assert_called_once()
        self.install.assert_not_called()
