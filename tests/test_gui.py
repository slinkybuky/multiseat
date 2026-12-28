"""Tests that drive the real Qt widgets offscreen."""

from __future__ import annotations

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")

try:
    from PyQt6.QtWidgets import QApplication, QComboBox, QTabWidget
except ImportError:  # pragma: no cover - the GUI is optional
    QApplication = None
    QComboBox = None
    QTabWidget = None

from multiseat.backend import render_commands
from multiseat.escalate import AgentResult
from multiseat.host import Card, Host
from multiseat.model import Device, Layout, Seat


def card(node: str, connector: str, boot_vga: bool = False) -> Card:
    return Card(
        node=node,
        devnode=f"/dev/dri/{node}",
        driver="test",
        sysfs=f"/sys/devices/{node}",
        drm_sysfs=f"/sys/class/drm/{node}",
        boot_vga=boot_vga,
        connectors=(f"{node}-{connector}",),
        connected=(f"{node}-{connector}",),
    )


def make_host() -> Host:
    return Host(
        distro_id="arch",
        pretty_name="Test Linux",
        package_manager="pacman",
        has_systemd=True,
        has_logind=True,
        audio_server="pipewire",
        tools={
            "weston": "/usr/bin/weston",
            "systemctl": "/usr/bin/systemctl",
            "loginctl": "/usr/bin/loginctl",
            "pkexec": "/usr/bin/pkexec",
        },
        lease_capable={"weston": False},
        cards=[card("card0", "DP-1", boot_vga=True), card("card1", "HDMI-A-1")],
        escalation="pkexec",
        user="tester",
    )


def make_layout() -> Layout:
    layout = Layout.new("tester")
    layout.seats.append(Seat(
        id="seat1", name="Living room", account_mode="temporary_guest",
        account_name="", compositor="weston", managed=True, enabled=True,
    ))
    layout.devices = [
        Device(
            id="monitor:Living", kind="Monitor", name="Living TV",
            path="/sys/class/drm/card1-HDMI-A-1", seat_id="seat1", connected=True,
            attrs={"card": "card1", "lease": "card1-HDMI-A-1",
                   "sysfs": "/sys/class/drm/card1-HDMI-A-1"},
        ),
        Device(
            id="input:living", kind="Keyboard + Mouse", name="Living keyboard",
            path="/sys/input/living", seat_id="seat1", connected=True,
            attrs={"sysfs": "/sys/input/living"},
        ),
        Device(
            id="audio:living", kind="Speaker", name="Living speaker",
            path="/sys/sound/card3", seat_id="seat1", connected=True,
            attrs={"sysfs": "/sys/sound/card3"},
        ),
    ]
    return layout


@unittest.skipIf(QApplication is None, "PyQt6 is not installed")
class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        from multiseat.gui import theme

        theme.apply(cls.app)

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self._old_cache = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = str(self.root / "cache")
        from multiseat.gui.app import MainWindow

        self.layout = make_layout()
        self.layout_path = self.root / "layout.json"

        def scan() -> list[Device]:
            # Pretend every assigned device is still plugged in.
            return [replace(device) for device in self.layout.devices]

        self.window = MainWindow(
            layout=self.layout,
            host=make_host(),
            layout_path=self.layout_path,
            discover=scan,
            hotplug=False,
        )

    def tearDown(self) -> None:
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        if self._old_cache is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = self._old_cache
        self.temporary.cleanup()

    def test_guest_desktop_selector(self):
        from multiseat.gui.simple import SimpleWindow
        host, layout = make_host(), make_layout()
        host.desktop = "KDE"
        host.tools["plasma"] = "/usr/bin/startplasma-wayland"
        layout.seat("seat1").compositor = "auto"
        window = SimpleWindow(layout=layout, host=host, layout_path=self.root / "guest.json",
                              discover=lambda: [replace(d) for d in layout.devices], hotplug=False)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        picker = next(box for box in window.board.findChildren(QComboBox)
                      if box.accessibleName() == "Desktop for Living room")
        self.assertIn("KDE Plasma", picker.currentText())
        picker.activated.emit(picker.findData("weston"))
        self.assertEqual(window.plan.seats["seat1"].compositor, "weston")
        self.assertFalse(self.window._cards["seat1"].account.isEnabled())
        self.assertFalse(self.window._cards["seat1"].managed.isEnabled())

    def settings_window(self):
        from multiseat.gui.simple import SimpleWindow
        layout = make_layout()
        window = SimpleWindow(layout=layout, host=make_host(), layout_path=self.root / "settings.json",
                              discover=lambda: [replace(d) for d in layout.devices], hotplug=False)
        self.addCleanup(window.close)
        return window

    def test_live_display_guard_and_preferences(self):
        window = self.settings_window()
        settings = window.settings
        self.assertFalse(settings.displays.isEnabled())
        settings.live.click()
        self.assertTrue(settings.displays.isEnabled())
        window._assign_device("monitor:Living", "seat0")
        self.assertFalse(window._live_timer.isActive())
        window._assign_device("input:living", "seat0")
        self.assertFalse(window._live_timer.isActive())
        settings.displays.click()
        window._assign_device("monitor:Living", "seat1")
        self.assertTrue(window._live_timer.isActive())
        settings.live.click()
        self.assertFalse(window._live_timer.isActive())
        self.assertFalse(settings.displays.isEnabled())
        settings.preferences.sync()
        reopened = self.settings_window()
        self.assertTrue(reopened.settings.displays.isChecked())
        self.assertFalse(reopened.live.isChecked())

    def test_update_handoff_and_failure(self):
        from unittest.mock import patch
        from multiseat import update
        window = self.settings_window()
        page = window.settings

        def finish():
            self.assertTrue(window._pool.waitForDone(3000))
            self.app.processEvents()

        with patch.object(update, "timer_enabled", return_value=True), \
             patch.object(update, "latest", return_value={"tag_name": "v999999.0.0"}), \
             patch.object(update, "check_and_download", return_value=self.root / "installer") as download, \
             patch.object(update, "open_installer", side_effect=OSError("denied")) as launch, \
             patch("multiseat.gui.safety.pending", return_value=None):
            window.show()
            page.startup_check()
            finish()
            self.assertIn("Update available", window.tabs.tabText(window.tabs.indexOf(page)))
            self.assertTrue(window.check_updates.isVisible())
            window.check_updates.click()
            finish()
            self.assertIs(window.tabs.currentWidget(), page)
            self.assertFalse(window.check_updates.isVisible())
            self.assertTrue(page.automatic.isChecked())
            self.assertTrue(page.install.isVisible())
            download.assert_not_called()
            launch.assert_not_called()
            page.install.click()
            finish()
            self.assertEqual(download.call_args.kwargs["release"]["tag_name"], "v999999.0.0")
            self.assertIn("denied", page.status.text())
            self.assertTrue(window.isVisible())
            self.assertTrue(page.check.isEnabled())
            launch.side_effect = None
            page.install.click()
            finish()
            launch.assert_called_with(self.root / "installer")
            self.assertFalse(window.isVisible())

    def test_manual_check_never_downloads_or_keeps_stale_updates(self):
        from unittest.mock import patch
        from multiseat import update
        window = self.settings_window()
        page = window.settings
        with patch.object(update, "timer_enabled", return_value=False), \
             patch.object(update, "latest", side_effect=[{"tag_name": "v999999.0.0"},
                                                        {"tag_name": "v0.0.1"}, OSError("offline")]), \
             patch.object(update, "download") as download, \
             patch("multiseat.gui.safety.pending", return_value=None):
            window.show()
            self.assertTrue(page.install.isHidden())
            for button, visible, text in ((window.check_updates, True, "available"),
                                          (page.check, False, "up to date"),
                                          (page.check, False, "offline")):
                button.click()
                self.assertTrue(window._pool.waitForDone(3000))
                self.app.processEvents()
                self.assertEqual(page.install.isVisible(), visible)
                self.assertIn(text, page.status.text())
                self.assertTrue(window.isVisible())
                download.assert_not_called()

    def test_live_move_and_rollback_popup(self):
        from unittest.mock import patch
        from multiseat.gui import safety
        from multiseat.gui.simple import SimpleWindow
        layout = make_layout()
        window = SimpleWindow(layout=layout, host=make_host(), layout_path=self.root / "live.json",
                              discover=lambda: [replace(d) for d in layout.devices], hotplug=False)
        self.addCleanup(window.close)
        before = layout.copy().to_dict()
        window.live.setChecked(True)
        window._assign_device("input:living", "seat0")
        self.assertTrue(window._live_timer.isActive())
        window._live_timer.stop()
        with patch.object(window, "_apply_clicked") as apply:
            window._auto_apply()
            apply.assert_called_once()
        with patch.object(safety, "pending", return_value={"previous": before, "deadline": 160}) as pending, \
             patch.object(safety.time, "time", return_value=100):
            window._ask_to_keep()
            self.assertIn("60 seconds", window._keep.label.text())
            pending.return_value = None
            window._keep._tick()
            self.assertIsNone(window._keep)
            self.assertIn("input:living", [d.id for d in window.layout.devices_for("seat1")])

    def test_same_name_combo_rows(self):
        from multiseat.gui.simple import SimpleWindow, DeviceLabel
        layout = make_layout()
        layout.devices.extend([
            Device("input:k", "Keyboard", "Combo", attrs={"input_group": "input:k"}),
            Device("input:m", "Mouse", "Combo", attrs={"input_group": "input:m"}),
        ])
        window = SimpleWindow(layout=layout, host=make_host(), layout_path=self.root / "combo.json",
                              discover=lambda: [replace(d) for d in layout.devices], hotplug=False)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        rows = {w.device_id: w for w in window.board.widget().findChildren(DeviceLabel)}
        parent = rows["bundle:name:combo"]
        single = rows["input:living"]
        self.assertEqual(parent.styleSheet(), single.styleSheet())
        self.assertEqual(parent.height(), single.height())
        self.assertIsNone(single.arrow)
        self.assertTrue(parent.arrow.isVisible())
        self.assertFalse(rows["input:m"].isVisible())
        parent.arrow.click()
        self.assertTrue(rows["input:m"].isVisible())
        self.assertTrue(rows["input:k"].isVisible())
        self.assertEqual(rows["input:k"].styleSheet(), single.styleSheet())
        parent.arrow.click()
        self.assertFalse(rows["input:k"].isVisible())

    def test_usb_functions(self):
        from PyQt6.QtWidgets import QPushButton
        from multiseat.gui.simple import SimpleWindow, DeviceLabel
        layout = make_layout()
        layout.devices.extend([
            Device("camera:a", "Camera", "Webcam HD", attrs={"usb": "/a"}),
            Device("audio:a", "Microphone", "Webcam", attrs={"usb": "/a"}),
            Device("camera:b", "Camera", "Webcam HD", attrs={"usb": "/b"}),
        ])
        window = SimpleWindow(layout=layout, host=make_host(), layout_path=self.root / "usb.json",
                              discover=lambda: [replace(d) for d in layout.devices], hotplug=False)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        self.assertEqual(list(window._bundles), ["bundle:/a"])

        def labels():
            return {w.device_id: w for w in window.board.widget().findChildren(DeviceLabel)}

        self.assertFalse(labels()["audio:a"].isVisible())
        next(b for b in window.board.widget().findChildren(QPushButton)
             if b.accessibleName().startswith("Show functions")).click()
        self.assertTrue(labels()["audio:a"].isVisible())
        window._assign_device("audio:a", "seat1")
        self.app.processEvents()
        self.assertNotIn("bundle:/a", labels())
        self.assertTrue(labels()["camera:a"].isVisible())
        window._assign_device("audio:a", "seat0")
        self.app.processEvents()
        self.assertTrue(labels()["audio:a"].isVisible())
        window._assign_device(labels()["bundle:/a"].device_id, "seat1")
        owners = {d.id: d.seat_id for d in window.layout.devices}
        self.assertEqual(owners["camera:a"], "seat1")
        self.assertEqual(owners["audio:a"], "seat1")
        self.assertEqual(owners["camera:b"], "seat0")

    def test_hotplug_from_worker_preserves_seat(self):
        from threading import Thread
        from unittest.mock import patch
        from PyQt6.QtTest import QTest
        from multiseat.gui.simple import SimpleWindow, DeviceLabel

        layout = make_layout()
        devices = list(layout.devices)
        with patch("multiseat.gui.app.HotplugWatcher") as watcher:
            window = SimpleWindow(layout=layout, host=make_host(), layout_path=self.root / "plug.json",
                                  discover=lambda: [replace(d) for d in devices])
        self.addCleanup(window.close)
        window.show()
        callback = watcher.call_args.args[0]

        def scan():
            with patch("multiseat.host.detect", return_value=make_host()):
                worker = Thread(target=callback, args=(None,))
                worker.start()
                worker.join()
                self.app.processEvents()
                self.assertTrue(window._rescan_timer.isActive())
                for _ in range(150):
                    QTest.qWait(20)
                    if not window._scanning and not window._rescan_timer.isActive():
                        break
                self.app.processEvents()
            return {w.device_id for w in window.board.widget().findChildren(DeviceLabel)}

        devices.append(Device("new", "Camera", "New camera", "/sys/devices/test"))
        self.assertIn("new", scan())
        window._assign_device("new", "seat1")
        cam = devices.pop()
        devices.append(Device("controls", "Other input", "Controls", cam.path))
        self.assertNotIn("new", scan())
        self.assertTrue(any("New camera" in window.offline.item(i).text()
                            for i in range(window.offline.count())))
        window.tabs.setCurrentIndex(1)
        devices.append(cam)
        self.assertIn("new", scan())
        self.assertEqual(window.tabs.currentIndex(), 1)
        self.assertFalse(any("New camera" in window.offline.item(i).text()
                             for i in range(window.offline.count())))
        self.assertIn("new", [d.id for d in layout.devices_for("seat1")])

    def test_single_gpu_drops(self):
        from PyQt6.QtCore import QMimeData, QPoint, Qt
        from PyQt6.QtGui import QDragEnterEvent, QDropEvent
        from multiseat.gui.simple import SimpleWindow, SeatDrop, DeviceLabel, MIME_DEVICE

        host = make_host()
        host.desktop = "KDE"
        host.tools.update(plasma="/usr/bin/startplasma-wayland", **{"native-kwin": "/opt/multiseat/native/broker"})
        host.cards = [replace(host.cards[0], connected=("card0-DP-1", "card0-DP-2"),
                              connectors=("card0-DP-1", "card0-DP-2"))]
        layout = make_layout()
        for device in layout.devices:
            device.seat_id = "seat0"
        layout.devices = [d for d in layout.devices if d.category != "monitor"]
        for i in (1, 2):
            path = f"/sys/class/drm/card0-DP-{i}"
            layout.devices.insert(i - 1, Device(
                id=f"monitor:{i}", kind="Monitor", name="Identical panel",
                path=path, seat_id="seat0", connected=True,
                attrs={"card": "card0", "connector": f"DP-{i}",
                       "lease": f"card0-DP-{i}", "sysfs": path}))
        window = SimpleWindow(layout=layout, host=host, layout_path=self.root / "simple.json",
                              discover=lambda: [replace(d) for d in layout.devices], hotplug=False)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        for key in ("monitor:2", "input:living"):
            board = window.board.widget()
            label = next(w for w in board.findChildren(DeviceLabel) if w.device_id == key)
            if key == "monitor:2":
                self.assertIn("card0 / DP-2", label.text())
            target = next(w for w in board.findChildren(SeatDrop) if w.seat_id == "seat1")
            mime = QMimeData()
            mime.setData(MIME_DEVICE, key.encode())
            args = (Qt.DropAction.MoveAction, mime, Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier)
            pos = QPoint(10, 10)
            self.app.sendEvent(target, QDragEnterEvent(pos, *args))
            drop = QDropEvent(pos.toPointF(), *args)
            self.app.sendEvent(target, drop)
            self.assertTrue(drop.isAccepted())
            self.app.processEvents()
            self.assertIn(key, [d.id for d in window.layout.devices_for("seat1")])
        self.assertEqual(window.layout.devices[0].seat_id, "seat0")
        self.assertEqual([s.display_mode for s in window.layout.seats], ["per_card", "shared"])

    def test_window_reflects_the_layout(self) -> None:
        self.assertEqual(len(self.window._cards), 2)
        self.assertEqual(self.window.table.rowCount(), len(self.layout.devices))
        self.assertIn("card0", self.window.subtitle.text())
        self.assertTrue(self.window.plan.ok, [str(i) for i in self.window.plan.errors])

    def test_adding_a_seat_rebuilds_the_cards(self) -> None:
        self.window._add_seat()
        self.assertEqual(len(self.layout.seats), 3)
        self.assertEqual(len(self.window._cards), 3)
        self.assertEqual(len(self.window._card_order), 3)

    def test_assigning_a_device_moves_it(self) -> None:
        self.window._assign_device("audio:living", "seat0")
        audio = next(device for device in self.layout.devices if device.id == "audio:living")
        self.assertEqual(audio.seat_id, "seat0")
        # Audio is optional, so removing it does not invalidate the seat.
        self.assertTrue(self.window.plan.ok)

    def test_removing_a_seat_returns_its_devices(self) -> None:
        self.window._confirm = lambda *_args, **_kwargs: True
        self.window._remove_seat("seat1")
        self.assertEqual([seat.id for seat in self.layout.seats], ["seat0"])
        self.assertTrue(all(device.seat_id == "seat0" for device in self.layout.devices))

    def test_main_seat_cannot_be_removed(self) -> None:
        self.window._confirm = lambda *_args, **_kwargs: True
        self.window._remove_seat("seat0")
        self.assertEqual(len(self.layout.seats), 2)

    def test_preview_dialog_shows_changes_and_commands(self) -> None:
        from multiseat.gui.app import PreviewDialog

        plan = self.window._filtered_plan()
        dialog = PreviewDialog(
            plan, self.window.host, render_commands(plan, self.window.host),
            read_only=True, parent=self.window,
        )
        tabs = dialog.findChild(QTabWidget)
        self.assertIsNotNone(tabs)
        assert tabs is not None
        self.assertGreaterEqual(tabs.count(), 2)
        self.assertEqual(tabs.tabText(0).split(" (")[0], "Changes")
        self.assertEqual(tabs.tabText(1), "Commands")
        dialog.reject()

    def test_apply_goes_through_the_agent(self) -> None:
        calls: list[tuple[str, dict]] = []

        def fake_agent(verb: str, payload: dict) -> AgentResult:
            calls.append((verb, payload))
            return AgentResult(
                ok=True, log=["done"],
                state={"version": 1, "mode": "per_card", "seats": {}, "units": []},
                used="pkexec",
            )

        self.window._agent = fake_agent
        self.window._submit = lambda function, on_result, on_error=None: on_result(function())
        self.window._apply(silent=True)
        self.assertEqual(calls and calls[0][0], "apply")
        self.assertEqual(self.window.applied.mode, "per_card")
        self.assertTrue(self.layout_path.exists())

    def test_validation_blocks_apply(self) -> None:
        self.layout.devices = []
        self.window._refresh()
        self.assertFalse(self.window.plan.ok)
        self.assertFalse(self.window.action_apply.isEnabled())

    def test_filter_hides_disconnected_devices(self) -> None:
        self.layout.devices[0].connected = False
        self.window._refresh()
        self.window.show_disconnected.setChecked(False)
        self.assertEqual(self.window.table.rowCount(), len(self.layout.devices) - 1)
        self.window.device_filter.setText("keyboard")
        self.assertEqual(self.window.table.rowCount(), 1)

    def test_mode_selector_updates_the_layout(self) -> None:
        index = self.window.mode_select.findData("lease")
        self.assertGreaterEqual(index, 0)
        self.window.mode_select.setCurrentIndex(index)
        self.assertEqual(self.layout.mode, "lease")
        self.assertEqual(self.window.plan.mode, "lease")
        self.assertIn("lease", self.window.mode_chip.text())

    def test_seat_can_override_the_default_display_mode(self) -> None:
        combo = self.window._cards["seat1"].findChild(QComboBox, "displayMode")
        self.assertIsNotNone(combo)
        assert combo is not None
        index = combo.findData("lease")
        self.assertGreaterEqual(index, 0)
        combo.setCurrentIndex(index)
        self.assertEqual(self.layout.seats[1].display_mode, "lease")
        self.assertEqual(self.window.plan.seats["seat1"].mode, "lease")


if __name__ == "__main__":
    unittest.main()
