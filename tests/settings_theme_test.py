"""Regresiones visuales de los controles de Ajustes con el tema oscuro."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QLabel,
    QScrollArea,
    QStyle,
    QStyleOptionButton,
    QTabWidget,
)

from rncli.config import Settings
from rncli.dialogs import SettingsDialog
from rncli.theme import app_stylesheet, theme


def indicator_colors(dialog: SettingsDialog, checkbox: QCheckBox) -> list[QColor]:
    option = QStyleOptionButton()
    checkbox.initStyleOption(option)
    rect = checkbox.style().subElementRect(
        QStyle.SubElement.SE_CheckBoxIndicator, option, checkbox
    )
    rect.moveTo(checkbox.mapTo(dialog, rect.topLeft()))
    image = dialog.grab().toImage()
    return [
        image.pixelColor(rect.x() + x, rect.y() + y)
        for x in range(rect.width())
        for y in range(rect.height())
    ]


def luminance(color: QColor) -> float:
    channels = [color.red() / 255, color.green() / 255, color.blue() / 255]
    linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(first: QColor, second: QColor) -> float:
    lighter, darker = sorted((luminance(first), luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def main() -> int:
    app = QApplication([])
    app.setStyle("Fusion")
    app.setStyleSheet(app_stylesheet("oscuro"))
    dialog = SettingsDialog(Settings(), [])
    dialog.resize(900, 700)
    dialog.show()
    app.processEvents()
    failures: list[str] = []

    def check(condition: bool, description: str) -> None:
        print(f"[{'ok  ' if condition else 'FALLO'}] {description}")
        if not condition:
            failures.append(description)

    pal = theme("oscuro")
    checked = indicator_colors(dialog, dialog.restore_check)
    unchecked = indicator_colors(dialog, dialog.copy_check)
    check(
        sum(color == QColor(pal["accent"]) for color in checked) >= 4,
        "el indicador seleccionado usa el color de acento del tema",
    )
    check(
        sum(color == QColor(pal["raised"]) for color in unchecked) >= 4,
        "el indicador deseleccionado usa el fondo elevado del tema",
    )

    tabs = dialog.findChild(QTabWidget)
    tabs.setCurrentIndex(1)
    app.processEvents()
    scroll = dialog.findChild(QScrollArea)
    viewport_color = scroll.viewport().grab().toImage().pixelColor(4, 4)
    check(
        viewport_color == QColor(pal["bg"]),
        f"la página de atajos usa el fondo del tema (recibido {viewport_color.name()})",
    )
    label = next(
        item
        for item in scroll.widget().findChildren(QLabel)
        if item.text() == "Nueva pestaña (elige agente)"
    )
    foreground = label.palette().color(QPalette.ColorRole.WindowText)
    ratio = contrast(foreground, viewport_color)
    check(
        ratio >= 4.5,
        f"las etiquetas de atajos tienen contraste legible (ratio {ratio:.2f}:1)",
    )

    dialog.close()
    dialog.deleteLater()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
