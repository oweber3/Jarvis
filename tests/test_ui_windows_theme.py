"""Every desktop window renders in the desktop theme.

Each window is built offscreen from demo data (``scripts/ui_windows.py``) and
rendered with ``grab()``; the checks sample the rendered pixels and compare
them with the palette in ``desktop_app.themes``, never with hardcoded values.
Nothing is ever shown on the screen. See ``desktop_app.spec.md`` (Theme System).
"""

from __future__ import annotations

import importlib.util
import os
from collections import Counter
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]

AMBER_HUE = (20, 55)
BLUE_HUE = (170, 260)


@pytest.fixture(scope="module")
def ui_windows():
    spec = importlib.util.spec_from_file_location("ui_windows_under_test", ROOT / "scripts" / "ui_windows.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _surface_names(image) -> Counter:
    """How many pixels of the image are each opaque colour name."""
    counts: Counter = Counter()
    step = 2
    for y in range(0, image.height(), step):
        for x in range(0, image.width(), step):
            colour = image.pixelColor(x, y)
            if colour.alpha() == 255:
                counts[colour.name()] += 1
    return counts


def _hue_share(image) -> tuple[int, int, int]:
    """(amber pixels, blue pixels, all sampled pixels) among clearly coloured pixels."""
    amber = blue = total = 0
    for y in range(0, image.height(), 2):
        for x in range(0, image.width(), 2):
            colour = image.pixelColor(x, y)
            total += 1
            if colour.alpha() < 255 or colour.hslSaturationF() < 0.4 or colour.valueF() < 0.35:
                continue
            hue = colour.hslHueF() * 360
            if AMBER_HUE[0] <= hue <= AMBER_HUE[1]:
                amber += 1
            elif BLUE_HUE[0] <= hue <= BLUE_HUE[1]:
                blue += 1
    return amber, blue, total


def _palette_surfaces() -> set[str]:
    from PyQt6.QtGui import QColor
    from desktop_app.themes import HUD_COLORS
    keys = ("bg_primary", "bg_secondary", "bg_tertiary", "bg_card", "bg_hover")
    return {QColor(HUD_COLORS[key]).name() for key in keys}


def _window_names():
    spec = importlib.util.spec_from_file_location("ui_windows_names", ROOT / "scripts" / "ui_windows.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return list(module.WINDOWS)


@pytest.mark.unit
@pytest.mark.parametrize("name", _window_names())
class TestEveryWindowUsesThePalette:
    def test_background_is_a_palette_surface(self, qapp, ui_windows, name):
        widget = ui_windows.build(name)
        if name in ("tray-menu", "reply-mode-menu"):
            pytest.skip("Menus have dedicated popup tests")
        image = ui_windows.render(widget)
        if name in ("face", "splash"):
            assert image.pixelColor(0, 0).alpha() == 0
            return
        counts = _surface_names(image)
        dominant, _ = counts.most_common(1)[0]
        assert dominant in _palette_surfaces(), (name, dominant)

    def test_accent_is_blue_not_amber(self, qapp, ui_windows, name):
        from PyQt6.QtGui import QFont
        from PyQt6.QtWidgets import QMessageBox, QWidget
        widget = ui_windows.build(name)
        if isinstance(widget, QMessageBox):
            # The warning triangle is the platform's own icon, not part of the theme.
            widget.setIcon(QMessageBox.Icon.NoIcon)
        # RGB subpixel smoothing adds amber and blue fringes to neutral text.
        # Use greyscale antialiasing for this colour measurement only.
        for control in [widget, *widget.findChildren(QWidget)]:
            font = control.font()
            font.setStyleStrategy(font.styleStrategy() | QFont.StyleStrategy.NoSubpixelAntialias)
            control.setFont(font)
        amber, blue, total = _hue_share(ui_windows.render(widget))
        # A few amber pixels are fine (a real warning line, emoji); amber chrome is not.
        assert amber <= blue or amber < total * 0.006, (name, amber, blue)


@pytest.mark.unit
class TestControlsUseThePalette:
    @pytest.mark.parametrize("name", ["crash-report", "unsupported-model"])
    def test_primary_buttons_use_the_primary_colour(self, qapp, ui_windows, name):
        from PyQt6.QtWidgets import QPushButton
        widget = ui_windows.build(name)
        widget.show()
        image = widget.grab().toImage()
        primary = [b for b in widget.findChildren(QPushButton) if b.objectName() == "primary"]
        assert primary, name
        button = primary[0]
        point = button.mapTo(widget, button.rect().topLeft())
        colour = image.pixelColor(point.x() + 6, point.y() + button.height() // 2)
        from desktop_app.themes import HUD_COLORS
        assert colour.name() == HUD_COLORS["accent_primary"]
        widget.close()

    def test_confirmation_dialog_confirm_is_the_themed_danger_button(self, qapp, ui_windows):
        from desktop_app.themes import HUD_COLORS
        widget = ui_windows.build("confirmation")
        assert widget.confirm_button.objectName() == "danger"
        assert HUD_COLORS["error"] in widget.styleSheet()
        widget.close()

    def test_log_viewer_buttons_follow_the_shared_button_style(self, qapp, ui_windows):
        from PyQt6.QtWidgets import QPushButton
        widget = ui_windows.build("log-viewer")
        for button in widget.findChildren(QPushButton):
            assert button.styleSheet() == "", button.text()
        widget.close()

    @pytest.mark.skipif(__import__("sys").platform == "darwin", reason="Native macOS menus")
    def test_reply_mode_menu_follows_live_desktop_appearance(self, qapp, ui_windows):
        from desktop_app import themes
        menu = ui_windows.build("reply-mode-menu")
        try:
            menu.show()
            for mode in ("light", "dark"):
                themes.set_appearance(mode)
                qapp.processEvents()
                img = menu.grab().toImage()
                assert img.pixelColor(0, 0).alpha() == 0
                assert img.pixelColor(4, img.height() // 2).name() == themes.PALETTES[mode]["bg_card"]
        finally:
            menu.close()
            themes.set_appearance("dark")


@pytest.mark.unit
class TestSplashReusesTheOrb:
    def test_splash_uses_the_selected_colour(self, qapp, ui_windows):
        from desktop_app.orb_widget import orb_colour
        from jarvis.config import update_config_values
        assert update_config_values({"orb_colour": "emerald"})
        orb_colour().reload()
        try:
            splash = ui_windows.build("splash")
            image = ui_windows.render(splash)
            pixel = image.pixelColor(image.width() // 2, image.height() // 2)
            assert pixel.green() > pixel.blue() > pixel.red()
            splash.close()
        finally:
            update_config_values({"orb_colour": "blue"})
            orb_colour().reload()


@pytest.mark.unit
class TestTrayContextMenu:
    def test_windows_11_tray_and_submenus_have_four_transparent_corners(self, qapp, ui_windows):
        from PyQt6.QtWidgets import QStyleFactory
        from desktop_app import themes

        if "windows11" not in QStyleFactory.keys():
            pytest.skip("Requires Qt's Windows 11 style")
        before = qapp.styleSheet()
        try:
            themes.apply_application_theme(qapp)
            menu = ui_windows.build("tray-menu")
            for popup in [menu, *(a.menu() for a in menu.actions() if a.menu())]:
                style = QStyleFactory.create("windows11")
                style.setParent(popup)
                popup.setStyle(style)
                popup.show()
                for mode in ("light", "dark"):
                    themes.set_appearance(mode)
                    qapp.processEvents()
                    image = popup.grab().toImage()
                    for x in (0, image.width() - 1):
                        for y in (0, image.height() - 1):
                            assert image.pixelColor(x, y).alpha() == 0, (popup.title(), mode, x, y)
                popup.close()
        finally:
            themes.set_appearance("dark")
            qapp.setStyleSheet(before)

    def test_the_tray_menu_and_its_submenus_have_readable_icons_when_colours_change(self, qapp):
        from types import SimpleNamespace
        from desktop_app import app as app_mod
        from desktop_app.themes import HUD_COLORS
        tray = app_mod.JarvisSystemTray.__new__(app_mod.JarvisSystemTray)
        tray.tray_icon = SimpleNamespace(setContextMenu=lambda menu: None)
        tray.is_listening = False
        tray.is_bundled = False
        tray.face_window = app_mod.FaceWindow()
        tray.create_menu()
        from desktop_app import themes
        from PyQt6.QtGui import QIcon
        from PyQt6.QtWidgets import QMenu
        import sys
        if sys.platform == "darwin":
            assert tray.settings_action.icon().isMask()
            return
        try:
            for mode in ("light", "dark"):
                themes.set_appearance(mode)
                qapp.processEvents()
                for menu in [tray.menu, tray.reply_mode_menu.menu, *tray.menu.findChildren(QMenu)]:
                    icons = [a.icon() for a in menu.actions() if a.isEnabled() and not a.isSeparator()]
                    assert icons
                    for icon in icons:
                        image = icon.pixmap(16, 16, QIcon.Mode.Normal).toImage()
                        pixels = (image.pixelColor(x, y) for x in range(16) for y in range(16))
                        ink = max(pixels, key=lambda c: c.alpha())
                        assert (ink.lightness() >= 128) == (mode == "dark")
        finally:
            themes.set_appearance("dark")
            tray.menu.close()


@pytest.mark.unit
class TestApplicationWideTheme:
    def test_parentless_dialogs_are_themed_once_the_application_is(self, qapp):
        """Static QMessageBox calls with no parent (tray prompts) cannot be styled one by one."""
        from PyQt6.QtGui import QColor
        from PyQt6.QtWidgets import QMessageBox
        from PyQt6.QtTest import QTest
        from desktop_app.themes import HUD_COLORS, apply_application_theme
        before = qapp.styleSheet()
        try:
            apply_application_theme(qapp)
            box = QMessageBox()
            box.setText("Reinstall GPU libraries?")
            box.show()
            QTest.qWait(30)
            image = box.grab().toImage()
            assert image.pixelColor(2, image.height() - 3).name() == QColor(HUD_COLORS["bg_primary"]).name()
            box.close()
        finally:
            qapp.setStyleSheet(before)


@pytest.mark.unit
class TestTrayMenuIcons:
    """The tray menu shows plain labels with line icons drawn from the palette."""

    def test_every_tray_item_and_reply_mode_carries_a_line_icon(self, qapp, ui_windows):
        menu = ui_windows.build("tray-menu")
        items = [action for action in menu.actions() if not action.isSeparator()]
        assert items and all(not action.icon().isNull() for action in items), [
            action.text() for action in items if action.icon().isNull()]
        reply_modes = menu._tray.reply_mode_menu.menu.actions()
        assert reply_modes and all(not action.icon().isNull() for action in reply_modes)
        menu.close()

    def test_status_dot_takes_the_status_colour(self, qapp, ui_windows):
        from PyQt6.QtGui import QColor
        from desktop_app.themes import HUD_COLORS
        menu = ui_windows.build("tray-menu")
        tray = menu._tray

        def dot():
            return tray.status_action.icon().pixmap(32, 32).toImage().pixelColor(16, 16).name()

        tray._show_listening_state(True)
        assert dot() == QColor(HUD_COLORS["success_light"]).name()
        assert tray.toggle_action.text() == "Stop Listening"
        tray._show_listening_state(False)
        assert dot() == QColor(HUD_COLORS["text_muted"]).name()
        assert tray.toggle_action.text() == "Start Listening"
        menu.close()


@pytest.mark.unit
class TestWindowHeaders:
    @pytest.mark.parametrize("name", ["settings", "log-viewer", "dictation-history", "runtime-status",
                                      "phone-access", "confirmation", "update-available"])
    def test_windows_have_plain_titles(self, qapp, ui_windows, name):
        from PyQt6.QtWidgets import QLabel
        widget = ui_windows.build(name)
        eyebrows = [label.text() for label in widget.findChildren(QLabel) if label.objectName() == "eyebrow"]
        assert not eyebrows and widget.windowTitle()
        widget.close()


@pytest.mark.unit
@pytest.mark.parametrize("name", _window_names())
def test_no_window_squeezes_wrapped_text_at_its_smallest_size(qapp, ui_windows, name, monkeypatch):
    """Shrinking a window as far as it goes never cuts wrapped text short (AGENTS.md, Qt layout rule)."""
    from PyQt6.QtTest import QTest
    from PyQt6.QtWidgets import QLabel, QMenu
    from desktop_app.qt_worker import KeepAliveWorker
    monkeypatch.setattr(KeepAliveWorker, "start", lambda self, *a: None)
    widget = ui_windows.build(name)
    if isinstance(widget, QMenu):
        widget.close()
        pytest.skip("menus size to their items")
    widget.show()
    QTest.qWait(20)
    widget.resize(1, 1)
    QTest.qWait(30)
    squeezed = [label.text()[:40] for label in widget.findChildren(QLabel)
                if label.isVisible() and label.wordWrap() and label.text()
                and label.height() < label.heightForWidth(label.width()) - 1]
    assert squeezed == [], (name, widget.size())
    widget.close()
