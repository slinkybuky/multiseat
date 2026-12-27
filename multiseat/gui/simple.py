"""The everyday window: graphics cards, seats and devices in plain words."""
import time

from PyQt6.QtCore import QMimeData, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QDrag
from PyQt6.QtWidgets import QApplication, QCheckBox, QSplitter
from .widgets import MIME_DEVICE
from PyQt6.QtWidgets import (QComboBox, QDialog, QGroupBox, QHBoxLayout, QLabel, QMessageBox,
                             QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from .. import gpu
from ..model import Seat
from ..planner import build_plan, primary_card
from . import safety
from .app import AppsDialog, MainWindow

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
        self.setWindowTitle("Multiseat")
        self.resize(1040, 820)
        root = QWidget()
        page = QVBoxLayout(root)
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
        split.addWidget(scroll)
        split.setChildrenCollapsible(False)
        split.setSizes([350, 350])
        for widget in (self.message, self.progress, split):
            page.addWidget(widget)
        bar = QHBoxLayout()
        self.apply_button = QPushButton("Apply changes")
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
        if not result.ok:
            QMessageBox.warning(self, "That did not work", "\n".join(result.errors) or "See Details.")

    def _problems(self):
        return [i.message if not i.seat_id else f"{self.layout.seat(i.seat_id).name}: {i.message}"
                for i in self.plan.errors]

    def _refresh(self):
        self.plan = build_plan(self.layout, self.host)
        if not self._busy:
            problems = self._problems()
            self.message.setText("Before you can apply:\n• " + "\n• ".join(problems) if problems
                                 else "Ready. Make your changes, then press Apply changes.")
        key = (self.layout.share_gpu, tuple((c.node, c.driver) for c in self.host.cards),
               tuple((s.id, s.name, tuple(s.apps)) for s in self.layout.seats),
               tuple((d.id, d.name, d.kind, d.seat_id, d.connected,
                       d.attrs.get("card"), d.attrs.get("connector")) for d in self.layout.devices))
        if key != self._drawn:
            self._drawn = key
            QTimer.singleShot(0, self._draw)  # not while a drop-down is still emitting

    def _section(self, title):
        box = QGroupBox(title)
        layout = QVBoxLayout(box)
        self.rows.addWidget(box)
        return layout

    def _row(self, parent, text, *widgets, device=None):
        row = QHBoxLayout()
        label = DeviceLabel(text, device.id) if device else QLabel(text)
        label.setWordWrap(True)
        row.addWidget(label, 1)
        for widget in widgets:
            row.addWidget(widget)
        parent.addLayout(row)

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

    def _draw(self):
        while self.rows.count():
            item = self.rows.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        present = [d for d in self.layout.devices if d.connected]
        main = primary_card(self.host)
        panel = QGroupBox("Seat layout")
        controls = QVBoxLayout(panel)
        share = QCheckBox("Allow multiple seats on the same GPU (DRM leases)")
        share.setChecked(gpu.sharing(self.layout, self.host.cards))
        share.toggled.connect(self._set_sharing)
        controls.addWidget(share)
        hint = QLabel("Drag monitors, keyboards, mice and other devices onto a seat below. Sharing the desktop GPU requires restarting its display session.")
        hint.setWordWrap(True)
        controls.addWidget(hint)
        controls.addWidget(self._button("Add empty seat", self._add_empty_seat))
        seat_row = QHBoxLayout()
        for seat in self.layout.seats:
            target = SeatDrop(seat)
            target.assigned.connect(self._assign_device)
            content = QVBoxLayout(target)
            card_name = gpu.seat_card(self.layout, self.host.cards, seat.id)
            content.addWidget(QLabel(card_name or "No GPU assigned"))
            owned = [d for d in present if d.seat_id == seat.id]
            for device in owned:
                title = device.name
                if device.category == "monitor":
                    title += f" · {device.attrs.get('card', '?')} / {connector(device)}"
                label = DeviceLabel(title, device.id)
                label.setWordWrap(True)
                content.addWidget(label)
            if not owned:
                content.addWidget(QLabel("Drop devices here"))
            content.addStretch()
            if seat.id != "seat0":
                content.addWidget(self._button("Extra apps…", lambda s=seat.id: self._edit_apps(s)))
                content.addWidget(self._button("Remove seat", lambda s=seat.id: self._remove(s)))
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
        for title, _ in TYPES:
            group = [d for d in present if d.category != "monitor" and type_of(d) == title]
            if group:
                box = self._section(title)
                for device in sorted(group, key=lambda d: d.name.casefold()):
                    self._row(box, device.name, self._picker(device), device=device)
        self.rows.addStretch()

    def _set_sharing(self, enabled):
        self.layout.share_gpu = enabled
        self._touch()

    def _add_empty_seat(self):
        seat_id = self.layout.next_seat_id()
        self.layout.seats.append(Seat(id=seat_id, name=f"Seat {len(self.layout.seats) + 1}",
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
        self.layout.seats.append(Seat(id=seat_id, name=f"Seat {len(self.layout.seats) + 1}",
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
        self._autosave.start()
        self._refresh()  # nothing is applied until you ask

    def _on_hotplug(self, event):
        if not self._busy:
            QTimer.singleShot(800, self._rescan_quietly)

    def _rescan_quietly(self):
        try:
            self._load_devices()  # new devices land on the main seat
        finally:
            self._refresh()

    def _auto_apply(self): pass

    def _apply_clicked(self):
        extra = any(s.id != "seat0" for s in self.layout.enabled_seats())
        self._refresh()
        if extra and self.plan.errors:
            QMessageBox.information(self, "Not ready yet", "\n".join(self._problems()))
            return
        warning = safety.restart_warning(self.plan)
        if warning and not self._confirm("Displays will restart", warning):
            return
        self._apply(silent=True)

    def _ask_to_keep(self):
        if safety.pending() and self._keep is None:
            self._keep = safety.KeepDialog(self)
            self._keep.finished.connect(lambda _: setattr(self, "_keep", None))
            self._keep.show()

    def _details(self):
        QMessageBox.information(self, "Details", safety.report(self.layout)
                                + ("\n\nLast result:\n" + "\n".join(self._last[-12:]) if self._last else ""))
