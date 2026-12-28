"""Graphical front end of the installer: options, live progress, clear result."""
import os
import re
import sys

from PyQt6.QtCore import QProcess, QThread, pyqtSignal
from PyQt6.QtWidgets import (QApplication, QDialog, QCheckBox, QHBoxLayout, QLabel, QMessageBox,
                             QPlainTextEdit, QProgressBar, QPushButton, QVBoxLayout, QWidget)

from . import __version__
from .update import latest, launch, newer, replace_installer, run_release

STEP = re.compile(r"^::step (\d+) (.+)$")
STEPS = 5


class Installer(QWidget):
    def __init__(self, script):
        super().__init__()
        self.script, self.pending, self.running = script, "", False
        self.setWindowTitle(f"Multiseat Setup {__version__}")
        self.resize(640, 440)
        page = QVBoxLayout(self)
        self.title = QLabel("Install Multiseat on this computer. You will be asked for your password.")
        self.title.setWordWrap(True)
        self.snapshot = QCheckBox("Take a system snapshot first (recommended)")
        self.snapshot.setChecked(True)
        self.updates = QCheckBox("Automatically install stable updates when no extra seats are running")
        self.updates.setChecked(True)
        self.bar = QProgressBar()
        self.bar.setRange(0, STEPS)
        self.bar.setValue(0)
        self.log = QPlainTextEdit(readOnly=True)
        for widget in (self.title, self.snapshot, self.updates, self.bar, self.log):
            page.addWidget(widget)
        row = QHBoxLayout()
        row.addStretch()
        self.button = QPushButton("Install")
        self.button.clicked.connect(self.install)
        self.close_button = QPushButton("Close")
        self.close_button.clicked.connect(self.close)
        row.addWidget(self.button)
        row.addWidget(self.close_button)
        page.addLayout(row)
        self.process = QProcess(self)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self.read)
        self.process.finished.connect(lambda code, _: self.done(code))
        self.process.errorOccurred.connect(self.failed_to_start)

    def install(self):
        self.running = True
        for widget in (self.button, self.close_button, self.snapshot, self.updates):
            widget.setEnabled(False)
        self.log.clear()
        self.bar.setValue(0)
        self.title.setText("Waiting for your password…")
        args = [] if self.snapshot.isChecked() else ["--no-snapshot"]
        args.append("--auto-updates" if self.updates.isChecked() else "--no-auto-updates")
        self.process.start("pkexec", ["bash", self.script, *args])

    def read(self):
        self.pending += bytes(self.process.readAllStandardOutput()).decode(errors="replace")
        *lines, self.pending = self.pending.split("\n")
        for line in lines:
            step = STEP.match(line)
            if step:
                self.bar.setValue(int(step[1]) - 1)
                self.title.setText(f"Step {step[1]} of {STEPS}: {step[2]}…")
            else:
                self.log.appendPlainText(line)

    def done(self, code):
        self.read()
        self.running = False
        self.close_button.setEnabled(True)
        if code == 0:
            self.bar.setValue(STEPS)
            self.title.setText("Multiseat is installed. Log out and back in, "
                               "then open Multiseat from your app menu.")
            self.button.hide()
            return
        if code in (126, 127) and self.bar.value() == 0:
            self.title.setText("Not installed: administrator permission was not given.")
        else:
            self.title.setText("Installation failed. The reason is at the end of the log below "
                               "(also in /var/log/multiseat-install.log).")
        self.button.setText("Try again")
        self.button.setEnabled(True)
        self.snapshot.setEnabled(True)
        self.updates.setEnabled(True)

    def failed_to_start(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.log.appendPlainText("Could not run pkexec. In a terminal, use: sudo ./multiseat-setup")
            self.done(1)

    def closeEvent(self, event):
        if self.running:  # the root process would carry on unseen
            event.ignore()
        else:
            event.accept()


class Download(QThread):
    progress = pyqtSignal(object, object)

    def __init__(self, release):
        super().__init__()
        self.release = release
        self.error = None

    def run(self):
        try:
            self.path = replace_installer(self.release, self.progress.emit)
        except Exception as error:
            self.error = error


class DownloadDialog(QDialog):
    def __init__(self, release):
        super().__init__()
        self.setWindowTitle("Updating Multiseat Setup")
        self.setMinimumWidth(400)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Downloading Multiseat Setup {release['tag_name']}…"))
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.amount = QLabel("Connecting…")
        layout.addWidget(self.bar)
        layout.addWidget(self.amount)
        self.worker = Download(release)
        self.worker.progress.connect(self.show_progress)
        self.worker.finished.connect(self.accept)

    def reject(self):
        if not self.worker.isRunning():
            super().reject()

    def show_progress(self, received, total):
        text = f"{received / 2**20:.1f} MiB"
        if total:
            self.bar.setRange(0, 100)
            self.bar.setValue(min(100, received * 100 // total))
            text += f" of {total / 2**20:.1f} MiB"
        self.amount.setText(text)


def update_installer(release):
    if not getattr(sys, "frozen", False):
        return run_release(release, "--this-version")
    dialog = DownloadDialog(release)
    dialog.worker.start()
    dialog.exec()
    dialog.worker.wait()
    if dialog.worker.error is not None:
        QMessageBox.critical(None, "Installer update failed", str(dialog.worker.error))
        return 1
    try:
        return launch(dialog.worker.path, "--this-version")
    except OSError as error:
        QMessageBox.critical(None, "Could not open updated installer", str(error))
        return 1


def run(script, *, check_updates=True):
    app = QApplication.instance() or QApplication([])
    tag = ""
    if check_updates:
        try:
            release = latest()
            tag = release["tag_name"]
            if newer(tag, __version__) and QMessageBox.question(
                None, "Newer version available",
                f"This installer is {__version__}. Install {tag} instead?",
                defaultButton=QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                return update_installer(release)
        except (OSError, ValueError, KeyError):
            pass  # offline: install this version
    window = Installer(script)
    if newer(tag, __version__):
        window.updates.setChecked(False)
    window.show()
    return app.exec()
