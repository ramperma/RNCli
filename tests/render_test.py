"""Verifica que el repintado parcial respeta regiones disjuntas de Qt."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["RNCLI_PYTE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from perf_test import FakeSession, process, settings
from PySide6.QtCore import QRect
from PySide6.QtGui import QRegion
from PySide6.QtWidgets import QApplication

from rncli.terminal import PAD_X, PAD_Y, TerminalWidget


class PaintRecorder(TerminalWidget):
    def __init__(self, *args, **kwargs) -> None:
        self.paint_regions: list[QRegion] = []
        super().__init__(*args, **kwargs)

    def paintEvent(self, event) -> None:  # noqa: N802 (API Qt)
        self.paint_regions.append(event.region())
        super().paintEvent(event)


def main() -> int:
    app = QApplication([])
    failures: list[str] = []

    def check(condition: bool, description: str) -> None:
        print(f"[{'ok  ' if condition else 'FALLO'}] {description}")
        if not condition:
            failures.append(description)

    term = PaintRecorder(FakeSession(), settings())
    term.resize(900, 600)
    term.show()
    process()
    term.clearFocus()
    term._cursor_on = False
    term._feed(b"hello\r\nworld\r\n")
    process()
    term.repaint()
    process()
    before = term.grab().toImage()
    term.paint_regions.clear()

    cell_w = max(1, int(term._cell_w))
    cell_h = max(1, int(term._cell_h))
    region = QRegion(QRect(int(PAD_X), int(PAD_Y), cell_w, cell_h)).united(
        QRegion(QRect(int(PAD_X), int(PAD_Y + 5 * cell_h), cell_w, cell_h))
    )
    term.update(region)
    process()
    partial_regions = [item for item in term.paint_regions if item.boundingRect() != term.rect()]
    check(
        bool(partial_regions) and partial_regions[0].rectCount() == 2,
        "Qt entrega el update disjunto como dos rectángulos",
    )
    after = term.grab().toImage()
    check(before == after, "un repintado parcial no altera pixels fuera de la región")

    requested_rows: list[int] = []
    original_row_for_paint = term._row_for_paint

    def record_row(abs_row: int) -> list:
        requested_rows.append(abs_row)
        return original_row_for_paint(abs_row)

    term._row_for_paint = record_row
    term._row_cache.clear()
    term.repaint(region)
    base = term._history_len() - term._scroll_offset
    check(
        set(requested_rows) == {base, base + 5},
        "una región disjunta solo convierte las filas dañadas",
    )

    term.close()
    term.deleteLater()
    process()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
