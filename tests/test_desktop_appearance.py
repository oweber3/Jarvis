"""Live desktop appearance, contrast and the independent orb colours."""
import pytest

from desktop_app import themes


def contrast(a, b):
    def luminance(value):
        rgb = [int(value[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        return sum(weight * (x / 12.92 if x <= .04045 else ((x + .055) / 1.055) ** 2.4)
                   for weight, x in zip((.2126, .7152, .0722), rgb))
    low, high = sorted((luminance(a), luminance(b)))
    return (high + .05) / (low + .05)


def choose(mode):
    """Save before applying, as Settings does. The app re-reads the saved choice whenever the config folder changes."""
    from jarvis.config import update_config_values
    assert update_config_values({"appearance": mode})
    themes.set_appearance(mode)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_every_surface_supports_readable_text_and_identifiable_controls(mode):
    palette = themes.PALETTES[mode]
    for surface in ("bg_primary", "bg_secondary", "bg_tertiary", "bg_card", "bg_hover"):
        for role in ("text_primary", "text_secondary", "text_muted", "success", "warning", "error", "focus"):
            assert contrast(palette[role], palette[surface]) >= 4.5, (role, surface)
        for role in ("control_border", "switch_on", "switch_off"):
            assert contrast(palette[role], palette[surface]) >= 3, (role, surface)
    for role in ("switch_on", "switch_off"):
        assert contrast(palette[role], palette["switch_thumb"]) >= 3


def test_open_windows_follow_live_changes_without_changing_orb(qapp):
    from PyQt6.QtWidgets import QDialog, QLabel, QVBoxLayout
    orb = dict(themes.ORB_PALETTE)
    windows = [QDialog(), QDialog()]
    try:
        for window in windows:
            QVBoxLayout(window).addWidget(QLabel("Test"))
            themes.apply_theme(window)
            window.show()
        for mode in ("light", "dark", "light"):
            choose(mode)
            qapp.processEvents()
            for window in windows:
                assert window.grab().toImage().pixelColor(3, 3).name() == themes.PALETTES[mode]["bg_primary"]
            assert themes.ORB_PALETTE == orb
    finally:
        for window in windows:
            window.close()
        choose("dark")


def test_match_system_treats_unreported_preference_as_dark():
    from PyQt6.QtCore import Qt
    assert themes.resolve_appearance("system", Qt.ColorScheme.Light) == "light"
    assert themes.resolve_appearance("system", Qt.ColorScheme.Unknown) == "dark"
    assert themes.resolve_appearance("light", Qt.ColorScheme.Dark) == "light"


def test_dropdown_menu_and_orb_menu_have_clear_outer_corners(qapp):
    from PyQt6.QtWidgets import QComboBox, QMenu
    from desktop_app.face_widget import FaceWindow

    themes.apply_application_theme(qapp)
    face = FaceWindow()
    combo = QComboBox()
    combo.addItems(["Light", "Dark", "Match system"])
    combo.show()
    menu = QMenu()
    menu.addAction("Settings")
    for mode in ("dark", "light"):
        choose(mode)
        combo.showPopup()
        qapp.processEvents()
        popup = combo.view().window()
        assert popup.grab().toImage().pixelColor(0, 0).alpha() == 0
        combo.hidePopup()
        for current in (menu, face.options_menu()):
            current.show()
            qapp.processEvents()
            assert current.grab().toImage().pixelColor(0, 0).alpha() == 0
            current.hide()
    choose("dark")
    combo.close()
    face.close()


def test_setup_links_retain_text_contrast_across_live_changes(qapp):
    from PyQt6.QtGui import QPalette
    from PyQt6.QtWidgets import QLabel
    themes.apply_application_theme(qapp)
    label = QLabel(themes.link("https://example.invalid", "Setup guide"))
    label.show()
    try:
        for mode in ("dark", "light", "dark"):
            choose(mode)
            qapp.processEvents()
            for role in (QPalette.ColorRole.Link, QPalette.ColorRole.LinkVisited):
                ink = label.palette().color(role).name()
                assert contrast(ink, themes.PALETTES[mode]["bg_card"]) >= 4.5
    finally:
        label.close()
