"""User preferences and the standalone installation's update controls."""
from PyQt6.QtCore import QSettings, Qt, pyqtSignal
from PyQt6.QtWidgets import (QCheckBox, QGroupBox, QHBoxLayout, QLabel, QProgressBar,
                             QPushButton, QVBoxLayout, QWidget)

from .. import __version__, update
from . import safety


class SettingsPage(QWidget):
    progress = pyqtSignal(object, object)

    def __init__(self, window):
        super().__init__()
        self.manager = window
        self.preferences = QSettings(str(window.layout_path.with_name("settings.ini")),
                                     QSettings.Format.IniFormat)
        page = QVBoxLayout(self)
        switching = QGroupBox("Hot-switching")
        options = QVBoxLayout(switching)
        self.live = self.preference("live", "Apply changes when I move a device")
        self.displays = self.preference("displays", "Include display devices")
        self.live.toggled.connect(self.displays.setEnabled)
        self.displays.setEnabled(self.live.isChecked())
        options.addWidget(self.live)
        nested = QHBoxLayout()
        nested.addSpacing(24)
        nested.addWidget(self.displays)
        options.addLayout(nested)
        options.addWidget(QLabel("Moving a display can restart sessions. Confirm changes within 60 seconds.",
                                 wordWrap=True))
        page.addWidget(switching)

        updates = QGroupBox("Updates")
        controls = QVBoxLayout(updates)
        row = QHBoxLayout()
        row.addWidget(QLabel(f"Multiseat {__version__}"))
        row.addStretch()
        self.check = QPushButton("Check for updates")
        self.check.clicked.connect(self.check_now)
        row.addWidget(self.check)
        controls.addLayout(row)
        self.status = QLabel("If an update is available, Multiseat will open the installer and close.",
                             wordWrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        controls.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.hide()
        self.progress.connect(self.show_progress)
        controls.addWidget(self.bar)
        self.automatic = QCheckBox("Automatically install stable updates when extra seats are idle")
        self.automatic.setEnabled(False)
        self.automatic.clicked.connect(self.change_timer)
        controls.addWidget(self.automatic)
        self.timer_status = QLabel(wordWrap=True)
        self.timer_status.setTextFormat(Qt.TextFormat.PlainText)
        controls.addWidget(self.timer_status)
        self.timer_busy = False
        self.manual_check = False
        page.addWidget(updates)
        page.addStretch()

    def preference(self, key, title):
        box = QCheckBox(title)
        box.setChecked(self.preferences.value(key, False, type=bool))
        box.toggled.connect(lambda checked: self.preferences.setValue(key, checked))
        return box

    def startup_check(self):
        """Announce available updates without starting an unattended GUI install."""
        def check():
            if update.timer_enabled():
                return update.latest()["tag_name"]

        def done(tag):
            if self.manual_check or self.manager._closing or not tag:
                return
            if update.newer(tag, __version__):
                tabs = self.manager.tabs
                tabs.setTabText(tabs.indexOf(self), "Settings · Update available")
                self.status.setText(f"Multiseat {tag} is available. Check for updates to open the installer.")
            else:
                self.status.setText("Multiseat is up to date.")

        def failed(message):
            if not self.manual_check and not self.manager._closing:
                self.status.setText(f"Startup check unavailable. {message}")

        self.manager._submit(check, done, failed)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.timer_busy:
            self.read_timer()

    def read_timer(self):
        self.timer_busy = True
        self.automatic.setEnabled(False)
        self.timer_status.setText("Reading update schedule…")

        def failed(message):
            self.timer_busy = False
            self.timer_status.setText(message)

        self.manager._submit(update.timer_enabled, self.timer_read, failed)

    def timer_read(self, enabled):
        self.timer_busy = False
        self.automatic.setChecked(enabled)
        self.automatic.setEnabled(True)
        self.timer_status.setText("Checks after boot and every six hours. This setting applies to all users."
                                  if enabled else "Changing this setting requires administrator approval.")

    def change_timer(self, enabled):
        self.timer_busy = True
        self.automatic.setEnabled(False)
        self.check.setEnabled(False)
        self.timer_status.setText("Waiting for administrator approval…")

        def done(state):
            self.check.setEnabled(True)
            self.timer_read(state)

        def failed(message):
            done(not enabled)
            self.timer_status.setText(message)

        self.manager._submit(lambda: update.set_timer(enabled), done, failed)

    def check_now(self):
        window = self.manager
        if window._busy or window._keep or safety.pending():
            self.status.setText("Finish the current seat change before updating.")
            return
        self.manual_check = True
        window.tabs.setTabText(window.tabs.indexOf(self), "Settings")
        window._busy_begin("Checking for updates…")
        window.progress.hide()
        self.status.setText("Checking for updates…")
        self.bar.setRange(0, 0)
        self.bar.show()
        window._submit(lambda: update.check_and_download(self.progress.emit),
                       self.downloaded, self.failed)

    def show_progress(self, received, total):
        self.manager._doing = "Downloading installer…"
        if total:
            self.bar.setRange(0, 100)
            self.bar.setValue(min(100, received * 100 // total))
        self.status.setText(f"Downloading installer… {received / 2**20:.1f} MiB")

    def failed(self, message):
        self.bar.hide()
        self.manager._busy_end()
        self.status.setText(f"Could not update. {message}")

    def downloaded(self, path):
        if self.manager._closing:
            return
        if path is None:
            self.bar.hide()
            self.manager._busy_end()
            self.status.setText("Multiseat is up to date.")
            return
        try:
            update.open_installer(path)
        except OSError as error:
            self.failed(str(error))
            return
        self.manager.close()
