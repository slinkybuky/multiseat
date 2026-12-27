"""The everyday window: graphics cards, seats and devices in plain words."""
import time

from PyQt6.QtCore import QTimer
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


class Choice(QComboBox):
    def wheelEvent(self, event):  # scrolling the page must never change a choice
        event.ignore()


class SimpleWindow(MainWindow):
    """Reuses MainWindow's scanning, hot-plug and apply logic with a new face."""

    def _build_ui(self):
        self.setWindowTitle("Multiseat")
        self.resize(760, 780)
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
        for widget in (self.message, self.progress, scroll):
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
        key = (tuple((c.node, c.driver) for c in self.host.cards),
               tuple((s.id, s.name, tuple(s.apps)) for s in self.layout.seats),
               tuple((d.id, d.seat_id, d.connected) for d in self.layout.devices))
        if key != self._drawn:
            self._drawn = key
            QTimer.singleShot(0, self._draw)  # not while a drop-down is still emitting

    def _section(self, title):
        box = QGroupBox(title)
        layout = QVBoxLayout(box)
        self.rows.addWidget(box)
        return layout

    def _row(self, parent, text, *widgets):
        row = QHBoxLayout()
        label = QLabel(text)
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
        for number, card in enumerate(self.host.cards, 1):
            mine = main and card.node == main.node
            box = self._section(f"Graphics card {number}: {card.driver or 'unknown'} ({card.node})"
                                + ("  —  your desktop runs here" if mine else ""))
            screens = [d for d in present if d.category == "monitor" and d.attrs.get("card") == card.node]
            for screen in screens:
                self._row(box, f"{screen.name} on {screen.attrs.get('connector', '?')}", self._picker(screen))
            if not screens:
                box.addWidget(QLabel("No monitor plugged in."))
            elif not mine or len(screens) > 1:
                self._row(box, "", self._button("Create a seat with this card",
                                               lambda c=card: self._seat_for(c)))
        seats = self._section("Seats")
        for seat in self.layout.seats:
            owned = [d.name for d in present if d.seat_id == seat.id]
            text = f"{seat.name}: " + (", ".join(owned) or "nothing assigned yet")
            extra = [] if seat.id == "seat0" else [
                self._button("Extra apps…", lambda s=seat.id: self._edit_apps(s)),
                self._button("Remove", lambda s=seat.id: self._remove(s))]
            self._row(seats, text, *extra)
        for title, _ in TYPES:
            group = [d for d in present if d.category != "monitor" and type_of(d) == title]
            if group:
                box = self._section(title)
                for device in sorted(group, key=lambda d: d.name.casefold()):
                    self._row(box, device.name, self._picker(device))
        self.rows.addStretch()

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
            screens = screens[-1:]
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
