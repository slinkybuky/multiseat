import unittest
from unittest.mock import Mock, patch

from multiseat import daemon, escalate


class DaemonAccessTests(unittest.TestCase):
    @patch("multiseat.escalate.time.sleep")
    @patch("multiseat.escalate._authorize")
    @patch("multiseat.escalate._connect")
    def test_start_once_and_wait(self, connect, authorize, sleep):
        connected = object()
        connect.side_effect = [FileNotFoundError(), ConnectionRefusedError(), connected]
        self.assertIs(escalate._daemon_connection(10), connected)
        authorize.assert_called_once_with(["/usr/bin/systemctl", "start", "multiseatd.service"])

    @patch("multiseat.daemon.SOCKET")
    @patch("multiseat.daemon.allowed", return_value=True)
    @patch("multiseat.escalate._authorize")
    @patch("multiseat.escalate._connect")
    def test_stale_session(self, connect, authorize, allowed, path):
        path.stat.return_value.st_uid = 0
        connected = object()
        connect.side_effect = [PermissionError(), connected]
        self.assertIs(escalate._daemon_connection(10), connected)
        authorize.assert_called_once_with(["/usr/bin/setfacl", "-m",
                                           f"u:{escalate.os.getuid()}:rw", str(path)])

    @patch("multiseat.daemon.allowed", return_value=False)
    @patch("multiseat.escalate._authorize")
    @patch("multiseat.escalate._connect", side_effect=PermissionError())
    def test_nonmember_denied(self, connect, authorize, allowed):
        result = escalate.run_agent("apply", {"require_rollback": True})
        self.assertFalse(result.ok)
        authorize.assert_not_called()

    @patch("multiseat.escalate._connect")
    def test_lost_reply_does_not_reapply(self, connect):
        conn = connect.return_value.__enter__.return_value
        conn.sendall.side_effect = BrokenPipeError()
        self.assertFalse(escalate.run_agent("apply", {"require_rollback": True}).ok)
        conn.sendall.assert_called_once()
        connect.assert_called_once()

    @patch("multiseat.daemon.subprocess.run")
    @patch("multiseat.daemon.allowed", side_effect=[True, False])
    @patch("multiseat.daemon.pwd.getpwnam", side_effect=[Mock(pw_uid=1000), Mock(pw_uid=1001)])
    @patch("multiseat.daemon.grp.getgrnam", return_value=Mock(gr_mem=["one", "two"]))
    def test_startup_acl_only_for_members(self, group, lookup, allowed, run):
        daemon.grant_current_members()
        self.assertEqual(run.call_args.args[0][2], "u:1000:rw")
