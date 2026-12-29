"""Autopilot provider checks for Settings. No model requests or screen access."""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from jarvis.autopilot import brains
from jarvis.config import load_settings
from jarvis.debug import debug_log
from .themes import set_role

_NAMES = {"codex": "ChatGPT (Codex)", "claude": "Claude", "api": "Custom API", "local": "Local"}


class AutopilotStatus(QWidget):
    """Show the saved choice and offer a separate, explicit change of Autopilot model."""

    def __init__(self, choice):
        super().__init__()
        self._choice = choice
        self._checks = {}
        self._pending = set()
        self._alternative = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        actions = QHBoxLayout()
        self.use = QPushButton()
        self.use.clicked.connect(self._choose)
        self.retry = QPushButton("Check again")
        self.retry.clicked.connect(self._retry)
        actions.addWidget(self.use)
        actions.addWidget(self.retry)
        actions.addStretch()
        layout.addLayout(actions)

    def _choose(self):
        if self._alternative:
            self._choice.setCurrentIndex(self._choice.findData(self._alternative))

    def _retry(self):
        self._checks.clear()
        self.refresh()

    def _checked(self, mode, reason):
        self._pending.discard(mode)
        self._checks[mode] = reason
        if self.isVisible():
            self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def _check(self, cfg, mode):
        """Return a problem, an empty string for ready, or None while checking a sign-in."""
        try:
            brain = brains.create(cfg, mode)
            if mode not in (brains.CODEX, brains.CLAUDE):
                brain.check()
                return ""
        except brains.BrainError as exc:
            reason = str(exc)
            return reason[:1].upper() + reason[1:] + "."
        from .setup_wizard import CloudModesPage, _CloudCheckWorker
        if mode not in self._checks:
            if mode not in self._pending:
                self._pending.add(mode)
                worker = _CloudCheckWorker(mode)
                worker.checked.connect(self._checked)
                worker.start()
            return None
        reason = self._checks[mode]
        if reason:
            if reason == "api_key_auth":
                return f"Sign in to {brain.name} with your subscription to use Autopilot."
            status = CloudModesPage.STATUS.get(reason, "could not be checked")
            return f"{brain.name} is {status}." if status.startswith("not ") else f"{brain.name} {status}."
        return ""

    def refresh(self):
        if not self.isVisible():
            return
        self._alternative = None
        try:
            cfg = load_settings()
            mode = brains.chosen(cfg, cfg.reply_mode)
            problem = self._check(cfg, mode)
            if problem is None:
                text = f"Checking {_NAMES[mode]} sign-in…"
            elif not problem:
                text = (f"{_NAMES[mode]} is configured. Connection untested."
                        if mode in (brains.LOCAL, brains.API) else f"Ready to use {_NAMES[mode]}.")
            else:
                text = problem
                for other in (cfg.reply_mode, brains.LOCAL):
                    if other == mode:
                        continue
                    result = self._check(cfg, other)
                    if result is None:
                        # Never change the destination of a visible button under the pointer.
                        text += f" Checking {_NAMES[other]} sign-in…"
                        break
                    if not result:
                        self._alternative = other
                        self.use.setText("Use " + _NAMES[other])
                        break
        except Exception as exc:
            debug_log(f"Autopilot settings check failed ({type(exc).__name__})", "desktop")
            text = problem = "Could not check the Autopilot model. Check the saved settings."
        self.use.setVisible(bool(self._alternative))
        self.retry.setEnabled(not self._pending)
        self.message.setText(text)
        set_role(self.message, "status-warning" if problem else "status-muted" if problem is None else "status-success")
