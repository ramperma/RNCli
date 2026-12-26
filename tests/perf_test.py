"""Pruebas focalizadas de caché, daño y layout sin procesos externos.

Uso:
    .venv/bin/python tests/perf_test.py [--benchmark]
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["RNCLI_PYTE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QObject, QRect, Signal
from PySide6.QtGui import QColor, QRegion
from PySide6.QtWidgets import QApplication

from rncli.terminal import PAD_X, PAD_Y, TerminalWidget
from rncli.vt_engine import BLANK, unpack_row


class FakeSession(QObject):
    dataReceived = Signal(bytes)

    def __init__(self) -> None:
        super().__init__()
        self.resizes: list[tuple[int, int]] = []
        self.writes: list[bytes] = []

    def resize(self, cols: int, rows: int) -> None:
        self.resizes.append((cols, rows))

    def write(self, data: bytes) -> None:
        self.writes.append(bytes(data))

    def is_alive(self) -> bool:
        return True


class RecordingTerminal(TerminalWidget):
    def __init__(self, session, settings) -> None:
        self.updated: list[tuple] = []
        super().__init__(session, settings)

    def update(self, *args) -> None:
        self.updated.append(args)
        super().update(*args)


def settings() -> SimpleNamespace:
    return SimpleNamespace(
        scrollback=1000,
        font_family="Monospace",
        font_size=12,
        cursor_blink=False,
        theme="modern_dark",
        copy_on_select=True,
        host_key="right_ctrl",
    )


def process() -> None:
    app = QApplication.instance()
    if app is not None:
        app.processEvents()


def main() -> int:
    app = QApplication([])
    failures: list[str] = []

    def check(condition: bool, description: str) -> None:
        print(f"[{'ok  ' if condition else 'FALLO'}] {description}")
        if not condition:
            failures.append(description)

    session = FakeSession()
    term = RecordingTerminal(session, settings())
    term.resize(900, 600)
    term.show()
    process()
    term._cursor_on = False
    term._apply_size()
    process()

    # LRU del atlas: al superar el límite se elimina un solo glifo viejo.
    atlas = term._atlas
    atlas.MAX_ENTRIES = 3
    atlas.clear()
    font = term._font
    color = QColor("white")
    for glyph in "abcd":
        atlas.pixmap(glyph, font, color, 0)
    check(len(atlas._cache) == 3, "el atlas conserva un límite de entradas")
    check("a" not in {key[0] for key in atlas._cache}, "el atlas expulsa el glifo menos usado")
    atlas.pixmap("b", font, color, 0)
    atlas.pixmap("e", font, color, 0)
    keys = {key[0] for key in atlas._cache}
    check("c" not in keys and "b" in keys, "el atlas actualiza el orden al reutilizar un glifo")

    # LRU de filas: una fila visitada no se elimina al llenar la caché.
    term._row_cache.clear()
    term._row_cache_cap = 3
    for row in (0, 1, 2):
        term._row_for_paint(row)
    term._row_for_paint(0)
    term._row_for_paint(3)
    check(1 not in term._row_cache and 0 in term._row_cache, "la caché de filas aplica LRU")

    blank_cells = unpack_row([(" ", "default", "default", 0)] * 2)
    check(all(cell is BLANK for cell in blank_cells), "las celdas vacías comparten BLANK")

    # El daño disjunto viaja como QRegion, no como un rectángulo que lo cubre todo.
    term._engine.take_damage = lambda: [
        (0, 0, term._screen.columns - 1),
        (5, 0, term._screen.columns - 1),
    ]
    term._cursor_mark = term._cursor_state()
    term.updated.clear()
    term._apply_damage()
    regions = [args[0] for args in term.updated if args and isinstance(args[0], QRegion)]
    check(bool(regions) and regions[-1].rectCount() == 2, "el daño disjunto usa QRegion exacto")

    # Mover el cursor sin daño de texto repinta las celdas vieja y nueva.
    term._engine.take_damage = list
    term._cursor_mark = (0, 0, False)
    term._screen.cursor.x = 4
    term._screen.cursor.y = 2
    term._screen.cursor.hidden = False
    term.updated.clear()
    term._apply_damage()
    regions = [args[0] for args in term.updated if args and isinstance(args[0], QRegion)]
    old_cell = QRect(int(PAD_X), int(PAD_Y), int(term._cell_w), int(term._cell_h))
    new_cell = QRect(
        int(PAD_X + 4 * term._cell_w),
        int(PAD_Y + 2 * term._cell_h),
        int(term._cell_w),
        int(term._cell_h),
    )
    check(
        bool(regions)
        and regions[-1].intersects(old_cell)
        and regions[-1].intersects(new_cell),
        "el movimiento del cursor invalida las celdas afectadas",
    )

    # Un refresh sin cambio de geometría no genera otro update.
    term._apply_size()
    process()
    term.updated.clear()
    term.refresh_layout()
    term.refresh_layout()
    check(not term.updated, "refresh_layout evita updates redundantes")

    if "--benchmark" in sys.argv:
        term._engine.take_damage = None
        del term._engine.take_damage
        start = time.perf_counter()
        for index in range(500):
            term._feed(f"benchmark-{index}\r\n".encode())
        feed_seconds = time.perf_counter() - start
        start = time.perf_counter()
        for _ in range(20):
            term.grab()
        paint_seconds = time.perf_counter() - start
        print(f"benchmark: 500 feeds={feed_seconds:.4f}s; 20 renders={paint_seconds:.4f}s")

    term.close()
    term.deleteLater()
    process()
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
