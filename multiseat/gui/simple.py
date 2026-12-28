"""The everyday window: graphics cards, seats and devices in plain words."""
from collections import Counter
import subprocess
import time

from PyQt6.QtCore import QMimeData, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QDrag
from PyQt6.QtWidgets import QApplication, QCheckBox, QTabWidget, QListWidget
from PyQt6.QtWidgets import (QComboBox, QDialog, QGroupBox, QHBoxLayout, QLabel, QMessageBox,
                             QProgressBar, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from .. import gpu
from ..desktops import desktop_key
from ..discovery import merge_devices
from ..model import Seat
from ..planner import build_plan, primary_card
from . import plasma, safety
from .app import AppsDialog, MainWindow
from .settings import SettingsPage
from .terminal import terminal_command
from .widgets import COMPOSITOR_LABELS, MIME_DEVICE

def connector(device):
    attrs = device.attrs
    return attrs.get("connector") or attrs.get("lease", "").removeprefix(
        f"{attrs.get('card')}-") or "unknown output"


def device_title(device):
    title = f"{device.kind}   ·   {device.name}"
    if device.category == "monitor":
        title += f" · {device.attrs.get('card', '?')} / {connector(device)}"
    return title


def device_bundles(devices, seat_id):
    groups = {}
    counts = Counter(d.attrs.get("input_group") for d in devices)
    for d in devices:
        if d.category == "monitor":
            continue
        group = d.attrs.get("input_group")
        identity = d.attrs.get("usb") or d.attrs.get("uniq")
        if not identity and group and counts[group] > 1:
            identity = group
        if not identity and d.name.strip():
            identity = "name:" + " ".join(d.name.casefold().split())
        if identity:
            groups.setdefault("bundle:" + identity, []).append(d)
    # A split device may have several remaining functions on each seat.
    return {key if seat_id == "seat0" else f"{key}:{seat_id}": sorted(parts, key=lambda d: d.kind)
            for key, parts in groups.items() if len(parts) > 1}


class DeviceLabel(QLabel):
    def __init__(self, text, device_id):
        super().__init__(text)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.device_id = device_id
        self.full_title = " ".join(text.splitlines())
        self.setAccessibleName(self.full_title)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(max(26, self.fontMetrics().height() + 12))
        self.setStyleSheet("QLabel { padding: 5px; border-radius: 5px; background: palette(base); } "
                           "QLabel:hover { background: palette(highlight); color: palette(highlighted-text); }")
        self.arrow = None
        self.press = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip(self.full_title + "\nDrag this device onto a seat")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.setText(self.fontMetrics().elidedText(
            self.full_title, Qt.TextElideMode.ElideMiddle, max(0, self.contentsRect().width() - 10)))
        arrow = self.arrow
        if arrow:
            arrow.move(self.width() - arrow.width() - 2, (self.height() - arrow.height()) // 2)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.press = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.press is None or not event.buttons() & Qt.MouseButton.LeftButton:
            return
        if (event.position().toPoint() - self.press).manhattanLength() < QApplication.startDragDistance():
            return
        self.press = None
        mime = QMimeData()
        mime.setData(MIME_DEVICE, self.device_id.encode())
        drag = QDrag(self)
        drag.setMimeData(mime)
        drag.setPixmap(self.grab())
        drag.setHotSpot(event.position().toPoint())
        drag.exec(Qt.DropAction.MoveAction)


class SeatDrop(QGroupBox):
    assigned = pyqtSignal(str, str)

    def __init__(self, seat):
        super().__init__(seat.name)
        self.seat_id = seat.id
        self.setAcceptDrops(True)
        self.setMinimumHeight(100)

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(MIME_DEVICE):
            event.acceptProposedAction()
            self.setStyleSheet("QGroupBox { border: 2px solid palette(highlight); border-radius: 6px; }")

    def dragLeaveEvent(self, event):
        self.setStyleSheet("")

    def dropEvent(self, event):
        self.setStyleSheet("")
        if event.mimeData().hasFormat(MIME_DEVICE):
            device_id = bytes(event.mimeData().data(MIME_DEVICE)).decode(errors="replace")
            event.acceptProposedAction()
            self.assigned.emit(device_id, self.seat_id)


class SimpleWindow(MainWindow):
    """Reuses MainWindow's scanning, hot-plug and apply logic with a new face."""

    def _build_ui(self):
        self._expanded = set()
        self._bundles = {}
        self.setWindowTitle("Multiseat")
        self.resize(1040, 820)
        root = QWidget()
        page = QVBoxLayout(root)
        header = QHBoxLayout()
        title = QLabel("Seats & devices")
        title.setObjectName("Title")
        header.addWidget(title)
        header.addStretch()
        self.check_updates = self._button("Check for updates", self._check_updates)
        header.addWidget(self.check_updates)
        header.addWidget(self._button("+ Add seat", self._add_empty_seat))
        page.addLayout(header)
        self._live_timer = QTimer(self)
        self._live_timer.setSingleShot(True)
        self._live_timer.timeout.connect(self._auto_apply)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        self.tabs = QTabWidget()
        self.board = QScrollArea()
        self.board.setWidgetResizable(True)
        self.offline = QListWidget()
        self.tabs.addTab(self.board, "Connected")
        self.tabs.addTab(self.offline, "Disconnected")
        self.settings = SettingsPage(self)
        self.tabs.addTab(self.settings, "Settings")
        self.tabs.currentChanged.connect(
            lambda _: self.check_updates.setVisible(self.tabs.currentWidget() is not self.settings))
        self.live = self.settings.live
        self.live.toggled.connect(self._live_timer.stop)
        self.settings.displays.toggled.connect(self._live_timer.stop)
        self._display_moves = {}
        for widget in (self.message, self.progress, self.tabs):
            page.addWidget(widget)
        self._scanning = False
        bar = QHBoxLayout()
        self.apply_button = QPushButton("Apply changes")
        self.apply_button.setObjectName("Primary")
        self.apply_button.clicked.connect(self._apply_clicked)
        self.stop_button = QPushButton("Stop extra seats")
        self.stop_button.clicked.connect(self._teardown)
        details = QPushButton("Details…")
        details.clicked.connect(self._details)
        for widget in (details, self.stop_button):
            bar.addWidget(widget)
        bar.addStretch()
        bar.addWidget(self.apply_button)
        page.addLayout(bar)
        self.setCentralWidget(root)
        self.status = self.statusBar()
        self.watcher_label = QLabel()
        self._drawn, self._started, self._last = None, 0.0, []
        self._tick = QTimer(self)
        self._tick.timeout.connect(self._working)
        self._keep = None
        self._rescan_timer = QTimer(self)
        self._rescan_timer.setSingleShot(True)
        self._rescan_timer.timeout.connect(self._rescan_quietly)
        watch = QTimer(self)
        watch.timeout.connect(self._ask_to_keep)
        watch.start(2000)

    # the parts of MainWindow that drive its own widgets
    def _build_actions(self): pass
    def _rebuild_cards(self): pass
    def _arrange_cards(self): pass
    def _sync_buttons(self): pass
    def _poll_units(self): pass

    def _busy_begin(self, message):
        self._live_timer.stop()
        self.centralWidget().setEnabled(False)
        self._busy += 1
        self._started, self._doing = time.time(), message
        self.progress.show()
        self.apply_button.setEnabled(False)
        self.stop_button.setEnabled(False)
        self._tick.start(1000)
        self._working()

    def _busy_end(self):
        self._busy = max(0, self._busy - 1)
        if self._busy:
            return
        self.centralWidget().setEnabled(True)
        self._tick.stop()
        self.progress.hide()
        self.apply_button.setEnabled(True)
        self.stop_button.setEnabled(True)
        self._refresh()

    def _working(self):
        seconds = int(time.time() - self._started)
        slow = " Taking longer than usual: see Details." if seconds > 60 else ""
        self.message.setText(f"{self._doing} {seconds} s{slow}")

    def _report(self, result, title, *, silent=False):
        self._last = [*result.errors, *result.log]
        if result.ok:
            if title == "Apply":
                self._display_moves.clear()
            self._ask_to_keep()
            self.status.showMessage("Layout applied" if title == "Apply" else title, 4000)
        if not result.ok:
            QMessageBox.warning(self, "That did not work", "\n".join(result.errors) or "See Details.")

    def _problems(self):
        return [i.message if not i.seat_id else f"{self.layout.seat(i.seat_id).name}: {i.message}"
                for i in self.plan.errors]

    def _refresh(self):
        if not self.host.sharing_ready():
            gpu.configure(self.layout, self.host.cards, supported=False)
        self.layout.desktop_hint = desktop_key(self.host.desktop) or self.layout.desktop_hint
        self.plan = build_plan(self.layout, self.host)
        if not self._busy:
            problems = self._problems()
            self.message.setText("Before you can apply:\n• " + "\n• ".join(problems) if problems
                                 else "Drag devices between seats. Confirm changes within 60 seconds or the previous layout returns.")
        key = (self.layout.share_gpu, tuple((c.node, c.driver) for c in self.host.cards),
               self.host.desktop, self.host.sharing_ready(), tuple(self.host.compositors), tuple(self.host.lease_compositors()),
               tuple((s.seat_id, s.mode, s.compositor, s.account) for s in self.plan.seats.values()),
               tuple((s.id, s.name, s.enabled, s.compositor, s.display_mode, tuple(s.apps)) for s in self.layout.seats),
               tuple((d.id, d.name, d.kind, d.seat_id, d.connected,
                       d.attrs.get("usb"), d.attrs.get("input_group"), d.attrs.get("uniq"), tuple(d.members),
                       d.attrs.get("card"), d.attrs.get("connector")) for d in self.layout.devices))
        if key != self._drawn:
            self._drawn = key
            QTimer.singleShot(0, self._draw)  # not while a drop-down is still emitting

    def _check_updates(self):
        self.tabs.setCurrentWidget(self.settings)
        self.settings.check_now()

    def _button(self, text, action):
        button = QPushButton(text)
        button.clicked.connect(lambda _=False: action())
        return button

    def _bundle_row(self, content, key, parts):
        name = min((d.name for d in parts), key=len)
        kinds = " + ".join(dict.fromkeys(d.kind for d in parts))
        label = DeviceLabel(f"{kinds}   ·   {name}", key)
        label.setToolTip(label.full_title + "\nDrag the whole device or expand to move one function")
        label.setContentsMargins(0, 0, 24, 0)
        button = label.arrow = QPushButton(label)
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFixedSize(22, 22)
        button.setStyleSheet("QPushButton { padding: 0; margin: 0; border: none; "
                             "background: transparent; }")
        button.setAccessibleName(f"Show functions of {name}")
        content.addWidget(label)
        children = QWidget()
        column = QVBoxLayout(children)
        column.setContentsMargins(18, 0, 0, 0)
        titles = Counter(device_title(d) for d in parts)
        for d in parts:
            title = device_title(d)
            if titles[title] > 1:
                title += " · " + (d.members[0].rsplit("/", 1)[-1] if d.members else d.id)
            column.addWidget(DeviceLabel(title, d.id))
        content.addWidget(children)

        def toggle(opened):
            (self._expanded.add if opened else self._expanded.discard)(key)
            button.setText("▾" if opened else "▸")
            children.setVisible(opened)

        button.setChecked(key in self._expanded)
        toggle(button.isChecked())
        button.toggled.connect(toggle)

    def _draw(self):
        self.offline.clear()
        for d in self.layout.devices:
            if not d.connected:
                seat = self.layout.seat(d.seat_id)
                self.offline.addItem(f"{d.kind}  ·  {d.name}  —  {seat.name if seat else d.seat_id}")
        self.tabs.setTabText(1, f"Disconnected ({self.offline.count()})")
        present = [d for d in self.layout.devices if d.connected]
        main = primary_card(self.host)
        self._bundles = {}
        panel = QGroupBox("Seat layout")
        controls = QVBoxLayout(panel)
        share = QCheckBox("Share the GPU without restarting the main desktop")
        supported = self.host.sharing_ready()
        share.setEnabled(supported)
        share.setChecked(supported and gpu.sharing(self.layout, self.host.cards))
        share.toggled.connect(self._set_sharing)
        controls.addWidget(share)
        if "KDE" in self.host.desktop.upper() and (plasma.enabled() or
                (main and len(self.host.cards_with_outputs()) > 1)):
            label = ("Restore all GPUs to Plasma at next login" if plasma.enabled() else
                     f"Use only {main.node} ({main.driver}) for Plasma at next login…")
            controls.addWidget(self._button(label, self._plasma_gpu))
        share.setToolTip("Each guest uses a separate monitor on the main GPU." if supported else
                         "Only dedicated GPUs are available. Sharing needs the Plasma Wayland integration.")
        seat_row = QHBoxLayout()
        for seat in self.layout.seats:
            target = SeatDrop(seat)
            target.assigned.connect(self._assign_device)
            content = QVBoxLayout(target)
            card_name = gpu.seat_card(self.layout, self.host.cards, seat.id)
            planned = self.plan.seats.get(seat.id)
            account = planned.account if planned else "Disabled"
            chip = QLabel(f"{seat.id}   ·   {card_name or 'No display'}   ·   {account}")
            chip.setObjectName("Chip")
            content.addWidget(chip)
            if not seat.is_main() and planned:
                choices = QComboBox()
                resolved = COMPOSITOR_LABELS.get(planned.compositor, "Unavailable")
                auto = "Follow main desktop"
                if seat.compositor == "auto":
                    if planned.mode == "lease":
                        auto = "Shared GPU"
                    elif self.host.desktop and desktop_key(self.host.desktop) != planned.compositor:
                        auto = "Fallback"
                    auto += f" · {resolved}"
                if planned.mode == "native":
                    auto = "Native display · Plasma"
                    choices.setEnabled(False)
                choices.addItem(auto, "auto")
                for key in self.host.compositors:
                    if planned.mode != "lease" or self.host.lease_capable.get(key):
                        choices.addItem(COMPOSITOR_LABELS[key], key)
                if choices.findData(seat.compositor) < 0:
                    choices.addItem(f"{seat.compositor} (unavailable)", seat.compositor)
                choices.setCurrentIndex(0 if planned.mode == "native" else choices.findData(seat.compositor))
                choices.setAccessibleName(f"Desktop for {seat.name}")
                choices.activated.connect(
                    lambda index, s=seat, box=choices: self._set_desktop(s, box.itemData(index)))
                content.addWidget(choices)
                note = QLabel("Temporary guest · Automatic sign-in")
                note.setToolTip("End this session with Stop extra seats. Guest files are temporary.")
                content.addWidget(note)
            actions = QHBoxLayout()
            actions.addWidget(self._button("Terminal", lambda sid=seat.id: self._terminal(sid)))
            if seat.id != "seat0":
                actions.addWidget(self._button("Apps…", lambda sid=seat.id: self._edit_apps(sid)))
                actions.addWidget(self._button("Remove", lambda sid=seat.id: self._remove(sid)))
            actions.addStretch()
            content.addLayout(actions)
            owned = [d for d in present if d.seat_id == seat.id]
            bundles = device_bundles(owned, seat.id)
            self._bundles.update(bundles)
            grouped = {d.id: key for key, parts in bundles.items() for d in parts}
            for device in sorted(owned, key=lambda d: (d.category != "monitor", d.kind)):
                key = grouped.get(device.id)
                if not key:
                    content.addWidget(DeviceLabel(device_title(device), device.id))
                elif device is bundles[key][0]:
                    self._bundle_row(content, key, bundles[key])
            if not owned:
                content.addWidget(QLabel("Drop devices here"))
            content.addStretch()
            seat_row.addWidget(target, 1)
        controls.addLayout(seat_row)
        previous = self.board.takeWidget()
        if previous is not None:
            previous.deleteLater()
        self.board.setWidget(panel)

    def _plasma_gpu(self):
        main = primary_card(self.host)
        enable = not plasma.enabled()
        if enable:
            if not main or not main.connected:
                return
            message = (f"At your next login, Plasma will use only {main.node} ({main.driver}). "
                       "Other GPUs will be available to extra seats. Their monitors may stay blank "
                       "until you start those seats, even after a seat rollback. "
                       "Undo here and log in again to restore them to Plasma. Continue?")
        else:
            message = "Remove the Multiseat GPU restriction from your next Plasma login?"
        if not self._confirm("Plasma GPU selection", message):
            return
        try:
            plasma.configure(main, enable)
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Cannot change Plasma settings", str(error))
            return
        self._drawn = None
        self._refresh()
        self.status.showMessage("Saved. Log out and back in for this change to take effect.", 10000)

    def _set_desktop(self, seat, desktop):
        seat.compositor = desktop
        self._touch()

    def _set_sharing(self, enabled):
        self.layout.share_gpu = enabled
        self._touch()

    def _add_empty_seat(self):
        seat_id = self.layout.next_seat_id()
        self.layout.seats.append(Seat(id=seat_id, name=f"Seat {seat_id[4:]}",
                                      account_mode="temporary_guest", account_name=""))
        self._touch()

    def _remove(self, seat_id):
        for device in self.layout.devices:
            if device.seat_id == seat_id:
                device.seat_id = "seat0"
        self.layout.seats = [s for s in self.layout.seats if s.id != seat_id]
        self._touch()

    def _edit_apps(self, seat_id):
        seat = self.layout.seat(seat_id)
        dialog = AppsDialog(seat, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            seat.apps = dialog.commands()
            self._touch()

    def _touch(self):
        gpu.configure(self.layout, self.host.cards, supported=self.host.sharing_ready())
        self._live_timer.stop()
        self._autosave.start()
        self._refresh()

    def _on_hotplug(self, event):
        if not self._closing and not self._rescan_timer.isActive():
            self._rescan_timer.start(250)

    def _rescan_quietly(self):
        if self._closing:
            return
        if self._busy or self._keep or self._scanning:
            self._rescan_timer.start(500)
            return
        self._scanning = True

        def scan():
            from ..host import detect
            return detect(), self._discover()

        def done(result):
            self._scanning = False
            if self._closing:
                return
            if self._busy or self._keep:
                self._rescan_timer.start(500)
                return
            self.host, discovered = result
            devices = merge_devices(self.layout.devices, discovered)
            if devices != self.layout.devices:
                self.layout.replace_devices(devices)
                self._autosave.start()
            self._refresh()

        def failed(message):
            self._scanning = False
            if not self._closing:
                self.status.showMessage(f"Rescan failed: {message}", 5000)

        self._submit(scan, done, failed)

    def _terminal(self, seat_id):
        try:
            subprocess.Popen(terminal_command(seat_id), start_new_session=True)
        except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
            QMessageBox.warning(self, "Terminal unavailable", str(error))

    def _assign_device(self, device_id, seat_id):
        if self._busy or self._keep or not self.layout.seat(seat_id):
            return
        ids = {d.id for d in self._bundles[device_id]} if device_id in self._bundles else {device_id}
        changed = [d for d in self.layout.devices if d.connected and d.id in ids and d.seat_id != seat_id]
        if not changed:
            return
        for d in changed:
            if d.category == "monitor":
                original = self._display_moves.setdefault(d.id, d.seat_id)
                if original == seat_id:
                    del self._display_moves[d.id]
            d.seat_id = seat_id
        name = changed[0].name if len(changed) == 1 else f"{len(changed)} functions"
        self.status.showMessage(f"Moved {name} to {self.layout.seat(seat_id).name}.", 5000)
        self._touch()
        if self.live.isChecked() and self._display_moves and not self.settings.displays.isChecked():
            self.status.showMessage("Display changes are staged. Use Apply changes to switch seats.", 5000)
        elif self.live.isChecked() and (self.settings.displays.isChecked() or
                                        all(d.category != "monitor" for d in changed)):
            self._live_timer.start(900)

    def _auto_apply(self):
        if self._display_moves and not self.settings.displays.isChecked():
            return
        if self.live.isChecked() and not self._busy and not self._keep and self.plan.ok:
            self._apply_clicked()

    def _apply_clicked(self):
        self._live_timer.stop()
        if self._busy or self._keep:
            return
        self._refresh()
        if self.plan.errors:
            QMessageBox.information(self, "Not ready yet", "\n".join(self._problems()))
            return
        for action in self.plan.actions:
            if action.data.get("native_display") and self.screen().name() == action.data["argv"][-1]:
                QMessageBox.information(self, "Keep the confirmation visible",
                                        f"Move Multiseat to {action.data['argv'][-2]} before applying "
                                        "so you can confirm the new layout.")
                return
        warning = safety.restart_warning(self._filtered_plan())
        if warning and not self._confirm("Displays will restart", warning):
            return
        self._apply(silent=True)

    def _ask_to_keep(self):
        if not self._busy and self._keep is None and safety.pending():
            self._keep = safety.KeepDialog(self)
            self._keep.setWindowModality(Qt.WindowModality.WindowModal)
            self._keep.finished.connect(self._switch_finished)
            self._keep.show()

    def _switch_finished(self, _code):
        dialog, self._keep = self._keep, None
        if not dialog.kept and dialog.previous and not safety.pending():
            self._display_moves.clear()
            self.layout = type(self.layout).from_dict(dialog.previous)
            self._load_devices()
            self._touch()
            self.status.showMessage("Previous layout restored in editor.", 5000)
        dialog.deleteLater()

    def _details(self):
        QMessageBox.information(self, "Details", safety.report(self.layout)
                                + ("\n\nLast result:\n" + "\n".join(self._last[-12:]) if self._last else ""))
