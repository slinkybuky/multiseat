"""The everyday window: graphics cards, seats and devices in plain words."""
import subprocess
import time

from PyQt6.QtCore import QMimeData, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QDrag
from PyQt6.QtWidgets import QApplication, QCheckBox, QSplitter, QLineEdit
from PyQt6.QtWidgets import (QComboBox, QDialog, QGroupBox, QHBoxLayout, QLabel, QMessageBox,
                             QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from .. import gpu
from ..desktops import desktop_key
from ..model import Seat
from ..planner import build_plan, primary_card
from . import plasma, safety
from .app import AppsDialog, MainWindow
from .terminal import terminal_command
from .widgets import COMPOSITOR_LABELS, MIME_DEVICE

TYPES = (("Keyboards", "Keyboard"), ("Mice and touchpads", "Mouse"), ("Game controllers", "Gamepad"),
         ("Touch screens and tablets", "Touch|Tablet"), ("Speakers and headsets", "Speaker"),
         ("Microphones", "Microphone"), ("Cameras", "Camera"), ("Other", ""))


def type_of(device):
    return next(title for title, keys in TYPES if any(k in device.kind for k in keys.split("|")))


def connector(device):
    attrs = device.attrs
    return attrs.get("connector") or attrs.get("lease", "").removeprefix(
        f"{attrs.get('card')}-") or "unknown output"


class Choice(QComboBox):
    def wheelEvent(self, event):  # scrolling the page must never change a choice
        event.ignore()


class DeviceLabel(QLabel):
    def __init__(self, text, device_id):
        super().__init__(text)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.device_id = device_id
        self.press = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("Drag this device onto a seat")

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
        self.live = QCheckBox("Switch on drop")
        self.live.setToolTip("Apply all staged changes after a device move. Confirm within 60 seconds.")
        header.addWidget(self.live)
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
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.body = QWidget()
        self.rows = QVBoxLayout(self.body)
        scroll.setWidget(self.body)
        self.board = QScrollArea()
        self.board.setWidgetResizable(True)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.board)
        inventory = QWidget()
        listing = QVBoxLayout(inventory)
        listing.setContentsMargins(0, 0, 0, 0)
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("Find a device, GPU or connector…")
        self.search.textChanged.connect(self._filter)
        listing.addWidget(self.search)
        listing.addWidget(scroll)
        split.addWidget(inventory)
        split.setChildrenCollapsible(False)
        split.setSizes([350, 350])
        for widget in (self.message, self.progress, split):
            page.addWidget(widget)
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
            self._ask_to_keep()
            self.status.showMessage("Layout applied" if title == "Apply" else title, 4000)
        if not result.ok:
            QMessageBox.warning(self, "That did not work", "\n".join(result.errors) or "See Details.")

    def _problems(self):
        return [i.message if not i.seat_id else f"{self.layout.seat(i.seat_id).name}: {i.message}"
                for i in self.plan.errors]

    def _refresh(self):
        self.layout.desktop_hint = desktop_key(self.host.desktop) or self.layout.desktop_hint
        self.plan = build_plan(self.layout, self.host)
        if not self._busy:
            problems = self._problems()
            self.message.setText("Before you can apply:\n• " + "\n• ".join(problems) if problems
                                 else "Drag devices between seats. Confirm changes within 60 seconds or the previous layout returns.")
        key = (self.layout.share_gpu, tuple((c.node, c.driver) for c in self.host.cards),
               self.host.desktop, tuple(self.host.compositors), tuple(self.host.lease_compositors()),
               tuple((s.seat_id, s.mode, s.compositor, s.account) for s in self.plan.seats.values()),
               tuple((s.id, s.name, s.enabled, s.compositor, s.display_mode, tuple(s.apps)) for s in self.layout.seats),
               tuple((d.id, d.name, d.kind, d.seat_id, d.connected,
                       d.attrs.get("usb"), d.attrs.get("card"), d.attrs.get("connector")) for d in self.layout.devices))
        if key != self._drawn:
            self._drawn = key
            QTimer.singleShot(0, self._draw)  # not while a drop-down is still emitting

    def _filter(self, query):
        query = query.strip().casefold()
        for group in self.body.findChildren(QGroupBox):
            show = False
            for row in group.findChildren(QWidget, "deviceRow"):
                matches = query in group.title().casefold() or query in row.property("description")
                parent = row.property("bundle")
                if parent and not query and parent not in self._expanded:
                    matches = False
                row.setVisible(matches)
                show |= matches
            group.setVisible(show or query in group.title().casefold())

    def _section(self, title):
        box = QGroupBox(title)
        layout = QVBoxLayout(box)
        self.rows.addWidget(box)
        return layout

    def _row(self, parent, text, *widgets, device=None, toggle=None):
        wrapper = QWidget()
        wrapper.setObjectName("deviceRow")
        wrapper.setProperty("description", text.casefold())
        row = QHBoxLayout(wrapper)
        row.setContentsMargins(0, 0, 0, 0)
        if toggle:
            row.addWidget(toggle)
        label = DeviceLabel(text, device.id) if device else QLabel(text)
        label.setWordWrap(True)
        row.addWidget(label, 1)
        for widget in widgets:
            row.addWidget(widget)
        parent.addWidget(wrapper)
        return wrapper

    def _button(self, text, action):
        button = QPushButton(text)
        button.clicked.connect(lambda _=False: action())
        return button

    def _picker(self, device):
        box = Choice()
        for seat in self.layout.seats:
            box.addItem(seat.name, seat.id)
        box.setCurrentIndex(box.findData(device.seat_id))
        box.activated.connect(lambda _=0: self._assign_device(device.id, box.currentData()))
        return box

    def _bundle_row(self, box, key, parts):
        name = min((d.name for d in parts), key=len)
        kinds = " · ".join(d.kind for d in parts)
        button = QPushButton()
        button.setCheckable(True)
        button.setChecked(key in self._expanded)
        button.setText("▾" if button.isChecked() else "▸")
        button.setFixedWidth(32)
        button.setAccessibleName(f"Show functions of {name}")

        def toggle(opened):
            (self._expanded.add if opened else self._expanded.discard)(key)
            button.setText("▾" if opened else "▸")
            self._filter(self.search.text())

        button.toggled.connect(toggle)
        picker = Choice()
        picker.setAccessibleName(f"Move all functions of {name}")
        picker.setPlaceholderText("Multiple seats")
        for seat in self.layout.seats:
            picker.addItem(seat.name, seat.id)
        owners = {d.seat_id for d in parts}
        picker.setCurrentIndex(picker.findData(owners.pop()) if len(owners) == 1 else -1)
        picker.activated.connect(lambda _: self._assign_device(key, picker.currentData()))
        header = self._row(box, f"{name}  ·  {kinds}", picker, toggle=button)
        description = " ".join(f"{d.name} {d.kind}" for d in parts).casefold()
        header.setProperty("description", description)
        header.setToolTip(f"Move all functions together or expand to assign each one. USB {key.split('/')[-1]}")
        for d in parts:
            child = self._row(box, f"{d.kind}  ·  {d.name}", self._picker(d), device=d)
            child.layout().setContentsMargins(40, 0, 0, 0)
            child.setProperty("bundle", key)
            child.setProperty("description", description)

    def _draw(self):
        while self.rows.count():
            item = self.rows.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        present = [d for d in self.layout.devices if d.connected]
        main = primary_card(self.host)
        by_usb = {}
        for d in present:
            if d.category != "monitor" and d.attrs.get("usb"):
                by_usb.setdefault("bundle:" + d.attrs["usb"], []).append(d)
        self._bundles = {k: sorted(v, key=lambda d: d.kind) for k, v in by_usb.items() if len(v) > 1}
        grouped = {d.id for parts in self._bundles.values() for d in parts}
        panel = QGroupBox("Seat layout")
        controls = QVBoxLayout(panel)
        share = QCheckBox("Allow multiple seats on the same GPU (DRM leases)")
        share.setChecked(gpu.sharing(self.layout, self.host.cards))
        share.toggled.connect(self._set_sharing)
        controls.addWidget(share)
        if "KDE" in self.host.desktop.upper() and (plasma.enabled() or
                (main and len(self.host.cards_with_outputs()) > 1)):
            label = ("Restore all GPUs to Plasma at next login" if plasma.enabled() else
                     f"Use only {main.node} ({main.driver}) for Plasma at next login…")
            controls.addWidget(self._button(label, self._plasma_gpu))
        share.setToolTip("Sharing the main GPU replaces your desktop session. Save work first.")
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
                choices.addItem(auto, "auto")
                for key in self.host.compositors:
                    if planned.mode != "lease" or self.host.lease_capable.get(key):
                        choices.addItem(COMPOSITOR_LABELS[key], key)
                if choices.findData(seat.compositor) < 0:
                    choices.addItem(f"{seat.compositor} (unavailable)", seat.compositor)
                choices.setCurrentIndex(choices.findData(seat.compositor))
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
            for key, parts in self._bundles.items():
                if all(d.seat_id == seat.id for d in parts):
                    title = min((d.name for d in parts), key=len) + "  ·  " + " / ".join(d.kind for d in parts)
                    label = DeviceLabel(title, key)
                    label.setWordWrap(True)
                    label.setToolTip("Drag all functions together. Expand below to move just one.")
                    content.addWidget(label)
            for device in sorted(owned, key=lambda d: (d.category != "monitor", d.kind)):
                parts = self._bundles.get("bundle:" + device.attrs.get("usb", ""))
                if parts and all(d.seat_id == seat.id for d in parts):
                    continue
                title = f"{device.kind}   ·   {device.name}"
                if device.category == "monitor":
                    title += f" · {device.attrs.get('card', '?')} / {connector(device)}"
                label = DeviceLabel(title, device.id)
                label.setStyleSheet("QLabel { padding: 5px; border-radius: 5px; background: palette(base); } QLabel:hover { background: palette(highlight); color: palette(highlighted-text); }")
                label.setWordWrap(True)
                content.addWidget(label)
            if not owned:
                content.addWidget(QLabel("Drop devices here"))
            content.addStretch()
            seat_row.addWidget(target, 1)
        controls.addLayout(seat_row)
        previous = self.board.takeWidget()
        if previous is not None:
            previous.deleteLater()
        self.board.setWidget(panel)
        for number, card in enumerate(self.host.cards, 1):
            mine = main and card.node == main.node
            box = self._section(f"Graphics card {number}: {card.driver or 'unknown'} ({card.node})"
                                + ("  —  your desktop runs here" if mine else ""))
            screens = [d for d in present if d.category == "monitor" and d.attrs.get("card") == card.node]
            for screen in screens:
                self._row(box, f"{screen.name} on {connector(screen)}", self._picker(screen), device=screen)
            if not screens:
                box.addWidget(QLabel("No monitor plugged in."))
            elif (sum(d.seat_id == "seat0" for d in screens) > 1 if mine
                  else all(d.seat_id == "seat0" for d in screens)):
                self._row(box, "", self._button("Create a seat with this card",
                                               lambda c=card: self._seat_for(c)))
        if self._bundles:
            box = self._section("Multi-function USB devices")
            for key, parts in self._bundles.items():
                self._bundle_row(box, key, parts)
        for title, _ in TYPES:
            group = [d for d in present if d.category != "monitor" and d.id not in grouped and type_of(d) == title]
            if group:
                box = self._section(title)
                for device in sorted(group, key=lambda d: d.name.casefold()):
                    self._row(box, device.name, self._picker(device), device=device)
        self.rows.addStretch()
        self._filter(self.search.text())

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

    def _seat_for(self, card):
        screens = [d for d in self.layout.devices
                   if d.connected and d.category == "monitor" and d.attrs.get("card") == card.node]
        main = primary_card(self.host)
        if main and card.node == main.node:
            if QMessageBox.question(self, "Share your desktop's card?",
                                    "Your desktop will be replaced while the extra seat runs. Continue?"
                                    ) != QMessageBox.StandardButton.Yes:
                return
            self.layout.share_gpu = True
            screens = [d for d in screens if d.seat_id == "seat0"][-1:]
        seat_id = self.layout.next_seat_id()
        self.layout.seats.append(Seat(id=seat_id, name=f"Seat {seat_id[4:]}",
                                      account_mode="temporary_guest", account_name=""))
        for screen in screens:
            screen.seat_id = seat_id
        self._touch()
        QMessageBox.information(self, "Seat added", "Now give it a keyboard and mouse from the lists "
                                "below, then press Apply changes. Everything else stays with your desktop.")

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
        gpu.configure(self.layout, self.host.cards)
        self._live_timer.stop()
        self._autosave.start()
        self._refresh()

    def _on_hotplug(self, event):
        self._rescan_timer.start(800)

    def _rescan_quietly(self):
        if self._busy or self._keep:
            self._rescan_timer.start(1000)
            return
        try:
            from ..host import detect
            self.host = detect()
            self._load_devices()  # new devices land on the main seat
        except Exception as error:
            self.status.showMessage(f"Rescan failed: {error}", 5000)
        finally:
            self._refresh()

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
            d.seat_id = seat_id
        name = changed[0].name if len(changed) == 1 else f"{len(changed)} functions"
        self.status.showMessage(f"Moved {name} to {self.layout.seat(seat_id).name}.", 5000)
        self._touch()
        if self.live.isChecked():
            self._live_timer.start(900)

    def _auto_apply(self):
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
            self.layout = type(self.layout).from_dict(dialog.previous)
            self._load_devices()
            self._touch()
            self.status.showMessage("Previous layout restored in editor.", 5000)
        dialog.deleteLater()

    def _details(self):
        QMessageBox.information(self, "Details", safety.report(self.layout)
                                + ("\n\nLast result:\n" + "\n".join(self._last[-12:]) if self._last else ""))
