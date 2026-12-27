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
