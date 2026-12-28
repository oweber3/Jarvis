"""Document index requests from desktop Settings.

Choosing an item only asks for the change: the daemon (bundled thread or subprocess over stdin) or, with
no daemon running, the database applies it. See ``jarvis/documents/documents.spec.md``.
"""
from __future__ import annotations

import json
import threading
from PyQt6.QtWidgets import QMessageBox, QWidget

from jarvis.debug import debug_log

_DELETE_QUESTION = ("Delete the document search index?\n\nThis removes every stored passage of your documents "
                    "from Jarvis's database on this PC. Your documents themselves are not touched. It cannot be "
                    "undone; with document search on, the index is built again at the next check.")


def request_line(action: str) -> str:
    """The stdin line asking a subprocess daemon to ``rebuild``, ``delete`` or ``stop_sharing``."""
    from jarvis.daemon import DOCUMENTS_IPC_PREFIX
    return DOCUMENTS_IPC_PREFIX + json.dumps({"action": action})


def confirm_change(parent: QWidget, action: str) -> bool:
    if action == "rebuild":
        title = "Rebuild document index"
        question = ("Delete the stored document index and start a fresh pass? If Jarvis is stopped, "
                    "indexing starts when it next runs. Your documents are kept.")
    else:
        title = "Delete document index"
        question = _DELETE_QUESTION
    answer = QMessageBox.question(parent, title, question,
                                  QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                  QMessageBox.StandardButton.No)
    return answer == QMessageBox.StandardButton.Yes


def send_request(app, action: str) -> None:
    """Apply ``rebuild``, ``delete`` or ``stop_sharing`` through whichever daemon the app has, or directly.
    With no daemon, rebuild and delete both delete the index (it is built again at the next start) and
    ``stop_sharing`` has nothing to do."""
    debug_log(f"desktop requested document index {action}", "desktop")
    try:
        if getattr(app, "is_listening", False) and getattr(app, "is_bundled", False):
            from jarvis import daemon
            call = {"rebuild": daemon.rebuild_document_index,
                    "delete": daemon.delete_document_index,
                    "stop_sharing": daemon.stop_document_cloud_sharing}[action]
            # Deleting touches the database; keep it off the GUI thread.
            threading.Thread(target=call, daemon=True, name="tray-documents").start()
        elif getattr(app, "is_listening", False) and getattr(app, "daemon_process", None) is not None:
            app.daemon_process.stdin.write(request_line(action) + "\n")
            app.daemon_process.stdin.flush()
        elif action in ("rebuild", "delete"):
            from jarvis.documents import runtime
            runtime.delete_index()
    except Exception as exc:
        debug_log(f"desktop document request failed: {type(exc).__name__}", "desktop")
