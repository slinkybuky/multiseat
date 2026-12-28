"""Exercise the broker's actual socket and descriptor transfer without a GPU."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch


class BrokerTests(unittest.TestCase):
    def test_transfer_and_release(self):
        source = Path(__file__).resolve().parents[1] / "native/broker"
        loader = importlib.machinery.SourceFileLoader("broker", str(source))
        broker = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(broker)
        seat = f"seat{os.getpid()}"
        uid = os.getuid()
        # Use private socket names even when testing inside a patched session.
        tag = f"test-{os.getpid()}"
        real_socket = socket.socket

        class PrivateSocket(real_socket):
            def connect(self, address):
                super().connect(address.replace("multiseat-", tag))

            def bind(self, address):
                super().bind(address.replace("multiseat-", tag))

        with tempfile.TemporaryDirectory() as tmp, patch.object(socket, "socket", PrivateSocket), \
             patch.dict(os.environ, NOTIFY_SOCKET=tmp + "/notify"), \
             patch.object(broker.subprocess, "run"), \
             patch.object(broker.pwd, "getpwnam", side_effect=[SimpleNamespace(pw_uid=uid),
                                                              SimpleNamespace(pw_uid=uid + 1)]), \
             socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as host, \
             socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify, \
             ThreadPoolExecutor(1) as pool:
            broker.BASE = Path(tmp)
            (broker.BASE / "bin").mkdir()
            (broker.BASE / "bin/kwin_wayland").symlink_to(sys.executable)
            host.bind(f"\0multiseat-kwin-{uid}")
            host.listen()
            host.settimeout(3)
            notify.bind(tmp + "/notify")
            notify.settimeout(3)
            real_peer = broker.peer

            def peer(sock, expected):
                # The test runs both compositors under the same unprivileged uid.
                self.assertIn(expected, (uid, uid + 1))
                return real_peer(sock, uid)

            broker.peer = peer
            task = pool.submit(broker.run, "--serve", "main", "guest", seat, "card1", "DP-3", "HDMI-A-1")
            with host.accept()[0] as control, tempfile.TemporaryFile() as lease:
                control.settimeout(3)
                self.assertEqual(control.recv(256), b"lease /dev/dri/card1 DP-3 HDMI-A-1")
                socket.send_fds(control, [b"L"], [lease.fileno()])
                self.assertEqual(notify.recv(50), b"READY=1")
                with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as guest:
                    guest.settimeout(3)
                    guest.connect(f"\0multiseat-guest-{seat}")
                    _, fds, _, _ = socket.recv_fds(guest, 1, 1)
                    with os.fdopen(fds[0], "rb") as received:
                        self.assertTrue(os.path.sameopenfile(received.fileno(), lease.fileno()))
                self.assertFalse(task.done())
            task.result(3)
