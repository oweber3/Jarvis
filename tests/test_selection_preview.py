"""Preview presentation, including the subprocess confirmation transport."""
import json
import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PyQt6")
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QPlainTextEdit, QPushButton

from desktop_app.confirmation_dialog import SubprocessConfirmationRelay, show_desktop_confirmation_dialog
from jarvis.tools.confirmation_pipe import CONFIRM_ANSWER_IPC_PREFIX, PipeDialogPresenter


@pytest.mark.parametrize("action, answer", [("Escape", False), ("Accept", True),
                                            ("Copy", "copy"), ("Try again", "retry")])
def test_only_the_rendered_preview_can_be_answered_over_the_pipe(qapp, action, answer):
    dialogs, replies, lines = [], [], []

    def present(request, resolve):
        handle = show_desktop_confirmation_dialog(request, resolve)
        dialogs.append(handle)
        return handle

    sender = PipeDialogPresenter(lines.append)
    relay = SubprocessConfirmationRelay(sender.handle_answer_line, presenter=present)
    private = "<b>secret</b>__DIARY__:\n__CHAT__:payload"
    request = SimpleNamespace(id="xyz", tool_name="editSelection", action="edit", target="", consequence=None,
                              preview={"original": private, "result": "fixed", "reason": "", "hwnd": 0})
    sender(request, replies.append)
    assert "secret" not in lines[0] and "__DIARY__" not in lines[0]
    relay.handle_line(lines[0])
    qapp.processEvents()
    dlg = dialogs[0].dialog
    assert [field.toPlainText() for field in dlg.findChildren(QPlainTextEdit)] == [private, "fixed"]
    if action == "Escape":
        QTest.keyClick(dlg, Qt.Key.Key_Escape)
    else:
        buttons = {button.text().replace("&", ""): button for button in dlg.findChildren(QPushButton)}
        QTest.keyClick(buttons[action], Qt.Key.Key_Space)
    qapp.processEvents()
    assert replies == ["shown", answer]
    relay.close_all()


def test_edit_events_cannot_approve_or_consume_an_ordinary_dialog():
    replies = []
    sender = PipeDialogPresenter(lambda line: None)
    request = SimpleNamespace(id="regular", tool_name="file", action="delete", target="", consequence=None)
    sender(request, replies.append)
    for answer in ("shown", "copy", "retry", "true", False):
        sender.handle_answer_line(CONFIRM_ANSWER_IPC_PREFIX + json.dumps({"id": "regular", "approved": answer}))
    assert replies == [False]


def test_copy_only_preview_disables_accept_and_its_shortcut(qapp):
    from desktop_app.selection_preview import SelectionPreview
    dlg = SelectionPreview("sample", "edited", "Read-only.", 0)
    dlg.show()
    qapp.processEvents()
    accept = next(b for b in dlg.findChildren(QPushButton) if b.text().endswith("Accept"))
    assert not accept.isEnabled()
    QTest.keyClick(dlg, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert dlg.isVisible()
    dlg.reject()
