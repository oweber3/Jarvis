"""The desktop window around the web chat: an embedded browser on the page the daemon serves.

The page, its projects and its model picker are the web app (``webchat-ui``); this window gives it a
home in the desktop app, a status page while the daemon is not running, and keeps the browser on the
chat: any other link opens in the default browser. Before it loads the page it checks that the server
on the port is Jarvis's own (``jarvis.webchat.identity``), so another program holding the port is never
shown in a Jarvis window. See ``jarvis/webchat/webchat.spec.md``.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Callable, Optional

from PyQt6.QtCore import QObject, QTimer, QUrl, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QKeySequence, QShortcut
from PyQt6.QtWidgets import QLabel, QMainWindow, QPushButton, QStackedWidget, QVBoxLayout, QWidget

from desktop_app.themes import HUD_COLORS, apply_theme, line_icon
from jarvis.debug import debug_log
from jarvis.webchat import identity as web_chat_identity

try:
    from PyQt6.QtWebEngineCore import QWebEnginePage
    from PyQt6.QtWebEngineWidgets import QWebEngineView
    HAS_WEBENGINE = True
except ImportError:  # the optional PyQt6-WebEngine package is not installed
    QWebEnginePage = None
    QWebEngineView = None
    HAS_WEBENGINE = False

LOOPBACK = "127.0.0.1"
VERIFY_TIMEOUT_SEC = 2.0

# What answers on the chat port.
JARVIS = "jarvis"
FOREIGN = "foreign"
UNREACHABLE = "unreachable"

NOTICES = {
    "starting": ("Starting Jarvis", "Chat opens when listening is ready. On first use, finish the setup wizard."),
    "stopping": ("Stopping Jarvis", "Chat pauses with listening. It will reconnect when Jarvis starts again."),
    "stopped": ("Listening is stopped", "Choose Start Listening in the tray to use chat. "
                "On first use, finish the setup wizard in Help."),
    "crashed": ("Jarvis stopped unexpectedly", "Choose Start Listening from the tray to reconnect. "
                "If it happens again, see Help > Logs."),
    "waiting": ("Waiting for chat", "Jarvis is not serving the chat yet. Finish setup or check Help > Logs. "
                "The preferred port is under Settings > General."),
    "failed": ("Chat could not load", "Try again or restart listening from the tray. "
               "Check Help > Logs and the chat port in Settings > General if this continues."),
    "foreign": ("Another program is using the chat port",
                "Jarvis will only open its own page. Restart listening to try a free local port."),
    "browser": ("Embedded browser unavailable", "Try again to open the verified local chat in your default browser."),
}


def web_chat_url(port: int) -> str:
    return f"http://{LOOPBACK}:{port}/"


def is_chat_url(url: QUrl, port: int) -> bool:
    """Whether ``url`` is the chat page itself (the only address the window may show)."""
    return url.scheme() == "http" and url.host() == LOOPBACK and url.port() == port


# The check goes straight to the loopback port, never through a proxy from the environment.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def verify_web_chat(port: int, token: str, timeout: float = VERIFY_TIMEOUT_SEC,
                    what: str = "web chat") -> str:
    """Ask the server on ``port`` to prove it holds ``token``: ``JARVIS``, ``FOREIGN`` or ``UNREACHABLE``."""
    nonce = web_chat_identity.new_nonce()
    request = urllib.request.Request(f"http://{LOOPBACK}:{port}/api/identity?nonce={nonce}")
    try:
        with _DIRECT.open(request, timeout=timeout) as response:
            answer = json.loads(response.read(4096).decode("utf-8")).get("proof")
    except urllib.error.HTTPError:
        verdict = FOREIGN  # something answered, but not as Jarvis does
    except (urllib.error.URLError, OSError):
        verdict = UNREACHABLE
    except (ValueError, AttributeError):
        verdict = FOREIGN
    else:
        verdict = JARVIS if web_chat_identity.is_valid_proof(token, nonce, answer) else FOREIGN
    debug_log(f"{what}: the server on its port is {verdict}", "desktop")
    return verdict


def _open_externally(url: QUrl) -> None:
    if url.scheme() in ("http", "https"):
        debug_log("web chat: a link was opened in the default browser", "desktop")
        QDesktopServices.openUrl(url)


if HAS_WEBENGINE:
    class _ExternalLinkPage(QWebEnginePage):
        """A throw-away page for links that ask for a new window: it hands the address to the browser."""

        def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
            _open_externally(url)
            return False

    class _ChatPage(QWebEnginePage):
        """The chat page. It never leaves the chat: other addresses open in the default browser."""

        def __init__(self, port: int, parent=None) -> None:
            super().__init__(parent)
            self._port = port

        def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
            if is_chat_url(url, self._port):
                return True
            _open_externally(url)
            return False

        def createWindow(self, window_type):
            return _ExternalLinkPage(self)


class _VerifyBridge(QObject):
    """Carries a verdict from the check's thread to the window. It has no parent and the thread keeps
    it alive, so emitting never touches a window that was deleted meanwhile (Qt drops the delivery)."""

    verified = pyqtSignal(int, str)


class WebChatWindow(QMainWindow):
    """Hosts the web chat. ``view_factory`` builds the browser (``None`` means no embedded browser).

    ``identity()`` returns the running server's identity token, or ``None`` while it is not known. The
    page is loaded only after ``verifier(port, token)`` says the server on the port is Jarvis's own.
    """

    def __init__(self, port: int, daemon_status: str = "stopped", *,
                 view_factory: Optional[Callable[[], Optional[QWidget]]] = None, retry_ms: int = 2000,
                 identity: Callable[[], Optional[str]] = lambda: None,
                 verifier: Callable[[int, str], str] = verify_web_chat) -> None:
        super().__init__()
        self.setWindowTitle("Jarvis Chat")
        self.setWindowIcon(line_icon("chat", "text_secondary"))
        self.resize(1100, 760)
        self.setMinimumSize(520, 420)
        apply_theme(self)
        self._port = port
        self._retry_ms = retry_ms
        self._status = daemon_status
        self._loaded = False
        self._load_failed = False
        self._ever_requested = False
        self._identity = identity
        self._verifier = verifier
        self._attempt = 0
        # The attempt whose verified load is in the view; only its load may be shown.
        self._loading_attempt = -1
        self._bridge = _VerifyBridge()
        self._bridge.verified.connect(self._on_verified)

        factory = view_factory or self._default_view
        self.view: Optional[QWidget] = factory()
        self.has_embedded_view = self.view is not None
        self._stack = QStackedWidget()
        self.setCentralWidget(self._stack)
        self._notice_page, self._notice_title, self._notice_body, self._retry_button = self._build_notice()
        self._stack.addWidget(self._notice_page)
        if self.view is not None:
            self._stack.addWidget(self.view)
            self.view.loadFinished.connect(self._on_load_finished)  # type: ignore[attr-defined]

        self._page_timer = QTimer(self)
        self._page_timer.setSingleShot(True)
        self._page_timer.timeout.connect(self._failed)
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._load)
        # The platform's close keys (Ctrl+W, Cmd+W) hide the window; the tray keeps it.
        self._close_shortcut = QShortcut(self)
        self._close_shortcut.setKeys(QKeySequence.StandardKey.Close)
        self._close_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._close_shortcut.activated.connect(self.close)
        self.set_daemon_status(daemon_status)

    # -- construction --------------------------------------------------------------

    def _default_view(self) -> Optional[QWidget]:
        if not HAS_WEBENGINE:
            return None
        try:
            view = QWebEngineView()
            view.setPage(_ChatPage(self._port, view))
            view.page().setBackgroundColor(QColor(HUD_COLORS["bg_primary"]))
            view.renderProcessTerminated.connect(lambda *_: self._failed())
            return view
        except Exception as exc:  # Chromium could not start
            debug_log(f"web chat: could not create the embedded browser: {type(exc).__name__}", "desktop")
            return None

    def _build_notice(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(10)
        title = QLabel()
        title.setObjectName("title")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        body = QLabel()
        body.setObjectName("subtitle")
        body.setAlignment(Qt.AlignmentFlag.AlignCenter)
        body.setWordWrap(True)
        layout.addWidget(body)
        retry = QPushButton("Try again")
        retry.clicked.connect(self._retry_now)
        retry.setVisible(False)
        layout.addWidget(retry, alignment=Qt.AlignmentFlag.AlignCenter)
        return page, title, body, retry

    # -- state -----------------------------------------------------------------------

    def set_server_port(self, port: int) -> None:
        """An OS-assigned fallback is valid only for this daemon run."""
        if self._port == port:
            return
        self._port = port
        if HAS_WEBENGINE and isinstance(self.view, QWebEngineView):
            self.view.page()._port = port

    def refresh_appearance(self, previous) -> None:
        if HAS_WEBENGINE and isinstance(self.view, QWebEngineView):
            self.view.page().setBackgroundColor(QColor(HUD_COLORS["bg_primary"]))

    def set_daemon_status(self, status: str) -> None:
        """React to the daemon's lifecycle: ``starting``, ``running``, ``stopping``, ``stopped`` or ``crashed``."""
        was_running = self._status == "running"
        self._status = status
        if status != "running":
            self._attempt += 1  # checks and loads already under way no longer count
            self._retry_timer.stop()
            self._page_timer.stop()
            self._loaded = False
            self._ever_requested = False
            self._show_notice(status if status in NOTICES else "stopped")
            return
        if not self.has_embedded_view:
            self._show_notice("browser", retry=True)
            return
        if not was_running or not self._ever_requested:
            self._load_failed = False
            self._show_notice("waiting", retry=True)
            self._load()

    def _load(self) -> None:
        """Check who serves the port (off the GUI thread), then load the page if it is Jarvis."""
        if self.view is None or self._status != "running":
            return
        self._retry_timer.stop()
        self._page_timer.stop()
        self._ever_requested = True
        self._attempt += 1
        attempt, token = self._attempt, self._identity()
        if not token:
            self._on_verified(attempt, UNREACHABLE)
            return

        bridge, verifier, port = self._bridge, self._verifier, self._port

        def check() -> None:
            verdict = verifier(port, token)
            try:
                bridge.verified.emit(attempt, verdict)
            except RuntimeError:
                pass  # the application is shutting down

        threading.Thread(target=check, name="web-chat-verify", daemon=True).start()

    def _on_verified(self, attempt: int, verdict: str) -> None:
        if attempt != self._attempt or self._status != "running" or self.view is None:
            return  # a newer check or a daemon change has taken over
        if verdict == JARVIS:
            self._loading_attempt = attempt
            self._page_timer.start(15000)
            self.view.setUrl(QUrl(web_chat_url(self._port)))  # type: ignore[attr-defined]
            return
        self._loaded = False
        self._load_failed = True
        self._show_notice("foreign" if verdict == FOREIGN else "waiting", retry=True)
        self._retry_timer.start(self._retry_ms)

    def _on_load_finished(self, ok: bool) -> None:
        if self._status != "running" or self._loading_attempt != self._attempt:
            return
        if not ok:
            self._failed()
            return
        self._check_contents(self._attempt)

    def _check_contents(self, attempt: int) -> None:
        # A 200 for the document alone cannot tell us whether the JS and CSS also loaded.
        if attempt != self._attempt or self._status != "running":
            return
        if HAS_WEBENGINE and isinstance(self.view, QWebEngineView):
            self.view.page().runJavaScript(
                "!!document.querySelector('#root > *') && !!getComputedStyle(document.documentElement)"
                ".getPropertyValue('--background')",
                lambda ready: self._ready(attempt, ready))
        else:
            self._ready(attempt, True)

    def _ready(self, attempt: int, ready: bool) -> None:
        from PyQt6 import sip
        if sip.isdeleted(self) or attempt != self._attempt or self._status != "running":
            return
        if not ready:
            QTimer.singleShot(150, lambda: not sip.isdeleted(self) and self._check_contents(attempt))
            return
        self._loaded = True
        self._load_failed = False
        self._page_timer.stop()
        self._retry_timer.stop()
        self._stack.setCurrentWidget(self.view)

    def _failed(self) -> None:
        if self._status != "running":
            return
        self._attempt += 1
        self._page_timer.stop()
        self._loaded = False
        self._load_failed = True
        self._show_notice("failed", retry=True)
        self._retry_timer.start(self._retry_ms)

    def _retry_now(self) -> None:
        if self.view is None:
            import webbrowser
            url = self.verified_browser_url()
            if url:
                webbrowser.open(url)
            return
        self._load()

    def _show_notice(self, key: str, *, retry: bool = False) -> None:
        title, body = NOTICES[key]
        self._notice_title.setText(title)
        self._notice_body.setText(body)
        self._retry_button.setVisible(retry)
        self._stack.setCurrentWidget(self._notice_page)

    # -- reading (tests and the app) -------------------------------------------------

    def verified_browser_url(self) -> Optional[str]:
        """The chat address for the default browser once checked to be Jarvis's server, else ``None``.

        Blocks for at most ``VERIFY_TIMEOUT_SEC``. When the check fails the window says why.
        """
        token = self._identity()
        verdict = self._verifier(self._port, token) if token else UNREACHABLE
        if verdict == JARVIS:
            self._show_notice("browser", retry=True)
            return self.url
        self._show_notice("foreign" if verdict == FOREIGN else "waiting", retry=True)
        return None

    def is_showing_chat(self) -> bool:
        return self.view is not None and self._stack.currentWidget() is self.view

    def notice_text(self) -> str:
        return f"{self._notice_title.text()} {self._notice_body.text()}".strip()

    @property
    def url(self) -> str:
        return web_chat_url(self._port)


__all__ = ["WebChatWindow", "web_chat_url", "is_chat_url", "verify_web_chat", "HAS_WEBENGINE",
           "JARVIS", "FOREIGN", "UNREACHABLE"]
