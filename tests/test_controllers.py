"""Controller discovery and seat changes without touching live devices."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from multiseat import seats
from multiseat.discovery import discover_inputs
from multiseat.model import Layout, Seat
from tests.test_discovery import bitmap


class ControllerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.layout = Layout.new("main")
        self.layout.seats.append(Seat("seat1", "Guest"))
        self.hid = self.root / "0005:045E:0B22.0001"
        device = self.hid / "input/input1"
        (device / "capabilities").mkdir(parents=True)
        (device / "id").mkdir()
        (device / "id/bustype").write_text("0005")
        (device / "name").write_text("Xbox Wireless Controller")
        (device / "capabilities/key").write_text(bitmap([304]))
        self.uniq = "ab:cd:ef:12:34:56"
        (device / "uniq").write_text(self.uniq)
        (self.hid / "uevent").write_text(f"HID_UNIQ={self.uniq.upper()}\n")
        for node in ("input/input1/event4", "input/input1/js0", "hidraw/hidraw3"):
            (self.hid / node).mkdir(parents=True)
            (self.hid / node / "dev").touch()
        (self.root / "event4").symlink_to(device / "event4")
        (device / "event4/device").symlink_to(device)
        self.layout.devices = discover_inputs(self.root)
        self.pad, = self.layout.devices
        self.pad.seat_id = "seat1"

    def test_bluetooth_input_and_hidraw_move_together(self):
        self.assertEqual(self.pad.kind, "Gamepad")
        self.assertEqual(self.pad.id, "input:bt:" + self.uniq)
        found = seats.assignments(self.layout)
        self.assertEqual(set(found.values()), {("seat1", str(self.hid), "gamepad")})
        rules = seats.rules_text(found)
        self.assertIn('ATTRS{uniq}==i"' + self.uniq + '"', rules)
        self.assertIn('SUBSYSTEM=="hidraw", ENV{HID_UNIQ}==i"' + self.uniq.upper() + '"', rules)
        self.assertEqual(rules.count('GROUP:="root", MODE:="0660", TAG+="uaccess"'), 2)
        self.assertEqual(seats._controller_nodes(self.hid),
                         {"/dev/input/event4", "/dev/input/js0", "/dev/hidraw3"})
        if shutil.which("udevadm") and "verify" in subprocess.check_output(["udevadm", "--help"], text=True):
            path = self.root / "72-zz-multiseat.rules"
            path.write_text(rules)
            subprocess.run(["udevadm", "verify", str(path)], capture_output=True, check=True)

    def test_missing_input_uniq_uses_hid_identity(self):
        (self.hid / "input/input1/uniq").unlink()
        pad, = discover_inputs(self.root)
        self.assertEqual(pad.id, "input:bt:" + self.uniq.upper())
        self.assertIn("HID_UNIQ", seats.match_for(pad))

    def test_returned_pad_stays_private_while_guest_is_active(self):
        self.pad.seat_id = "seat0"
        rules = seats.rules_text(seats.assignments(self.layout))
        self.assertIn('ENV{ID_SEAT}="seat0"', rules)
        self.assertIn('MODE:="0660"', rules)
        self.layout.seats[1].enabled = False
        self.assertEqual(seats.assignments(self.layout), {})

    def test_usb_controller_has_private_joystick_and_event_nodes(self):
        self.pad.attrs = dict(usb="/sys/devices/usb/1-3", input_group="usb:pad",
                              vid="045e", pid="0b00", serial="ABC")
        rules = seats.rules_text(seats.assignments(self.layout))
        self.assertIn('ATTRS{serial}=="ABC"', rules)
        self.assertIn('KERNEL=="event*|js*|hidraw*"', rules)
        self.assertIn('GROUP:="root"', rules)

    def test_busy_reader_aborts_before_committing_new_rules(self):
        self.pad.attrs["hid"] = "/sys/devices/virtual"
        rules = self.root / "test.rules"
        state = self.root / "state.json"
        with patch.object(seats, "RULES", rules), patch.object(seats, "STATE", state), \
             patch.object(seats, "_controller_nodes", return_value={"/dev/input/event4"}), \
             patch.object(seats, "_controller_readers", return_value={"steam"}), \
             patch.object(seats.time, "monotonic", side_effect=[0, 3]):
            commands = []
            with self.assertRaisesRegex(RuntimeError, "steam"):
                seats.sync(self.layout, lambda cmd, **kw: commands.append(cmd))
            self.assertFalse(rules.exists())
            self.assertFalse(state.exists())
            self.assertIn("--action=add", commands[-2])
            self.assertIn("--subsystem-match=hidraw", commands[-2])
            self.assertIn("--subsystem-match=input", commands[-2])
