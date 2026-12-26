"""Motor de terminal: Rust (alacritty) si está compilado, pyte si no."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass

try:
    # RNCLI_PYTE=1 fuerza el motor de Python (equipos sin Rust y pruebas).
    if os.environ.get("RNCLI_PYTE"):
        raise ImportError("motor pyte forzado por RNCLI_PYTE")
    import rncli_native
except ImportError:
    rncli_native = None

NATIVE = rncli_native is not None

FLAG_BOLD = 1
FLAG_ITALIC = 1 << 1
FLAG_UNDERLINE = 1 << 2
FLAG_STRIKE = 1 << 3
FLAG_REVERSE = 1 << 4


@dataclass(slots=True)
class Cell:
    data: str = " "
    fg: object = "default"
    bg: object = "default"
    bold: bool = False
    italics: bool = False
    underscore: bool = False
    strikethrough: bool = False
    reverse: bool = False


BLANK = Cell()


def _cell_from_raw(raw) -> Cell:
    data, fg, bg, flags = raw
    # Las filas vacías tienen muchas celdas idénticas; compartir BLANK evita
    # crear (y retener) miles de objetos iguales en cada repintado.
    if data == " " and fg == "default" and bg == "default" and flags == 0:
        return BLANK
    return Cell(
        data=data,
        fg=fg,
        bg=bg,
        bold=bool(flags & FLAG_BOLD),
        italics=bool(flags & FLAG_ITALIC),
        underscore=bool(flags & FLAG_UNDERLINE),
        strikethrough=bool(flags & FLAG_STRIKE),
        reverse=bool(flags & FLAG_REVERSE),
    )


def unpack_row(raw) -> list[Cell]:
    return [_cell_from_raw(cell) for cell in raw]


class NativeRow(Sequence[Cell]):
    """Fila nativa que solo convierte las celdas que el pintado necesita."""

    __slots__ = ("_cells", "_raw")

    def __init__(self, raw) -> None:
        self._raw = raw
        self._cells: list[Cell | None] = [None] * len(raw)

    def __len__(self) -> int:
        return len(self._raw)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        cell = self._cells[index]
        if cell is None:
            cell = _cell_from_raw(self._raw[index])
            self._raw[index] = None
            self._cells[index] = cell
        return cell

    def __iter__(self):
        for index in range(len(self)):
            yield self[index]


class _Dirty(set):
    pass


class _RowView:
    def __init__(self, cells: Sequence[Cell]) -> None:
        self._cells = cells

    def __getitem__(self, col: int) -> Cell:
        return self._cells[col]

    def __iter__(self):
        return iter(self._cells)

    def get(self, col: int, default=None):
        if 0 <= col < len(self._cells):
            return self._cells[col]
        return default


class _Buffer:
    def __init__(self, engine: NativeEngine) -> None:
        self._engine = engine
        self._revision = -1
        self._rows: dict[int, _RowView] = {}

    def __getitem__(self, y: int) -> _RowView:
        y = int(y)
        revision = self._engine._revision
        if revision != self._revision:
            self._rows.clear()
            self._revision = revision
        row = self._rows.get(y)
        if row is None:
            row = _RowView(self._engine.row_view(self._engine.history_len() + y))
            self._rows[y] = row
            # La fachada solo necesita las filas visibles; evita retener
            # filas arbitrarias si un llamador sale del viewport.
            if len(self._rows) > max(32, self._engine.lines() * 2):
                self._rows.pop(next(iter(self._rows)))
        return row


class _HistoryTop:
    def __init__(self, engine: NativeEngine) -> None:
        self._engine = engine

    def __len__(self) -> int:
        return self._engine.history_len()

    def __getitem__(self, index: int):
        return dict(enumerate(self._engine.row(index)))


class _History:
    def __init__(self, engine: NativeEngine) -> None:
        self.top = _HistoryTop(engine)


class _Cursor:
    def __init__(self, engine: NativeEngine) -> None:
        self._engine = engine

    def snapshot(self) -> tuple[int, int, bool]:
        """Lee el cursor nativo una sola vez por snapshot."""
        return self._engine.cursor()

    @property
    def x(self) -> int:
        return self.snapshot()[0]

    @property
    def y(self) -> int:
        return self.snapshot()[1]

    @property
    def hidden(self) -> bool:
        return self.snapshot()[2]


class _Screen:
    """Fachada con la misma forma que pyte.HistoryScreen (pruebas y pintado)."""

    def __init__(self, engine: NativeEngine) -> None:
        self._engine = engine
        self.dirty: set = _Dirty()
        self.history = _History(engine)
        self.buffer = _Buffer(engine)
        self.cursor = _Cursor(engine)
        self.bell = False

    @property
    def columns(self) -> int:
        return self._engine.columns()

    @property
    def lines(self) -> int:
        return self._engine.lines()

    @property
    def title(self) -> str:
        return self._engine.title()

    @property
    def mode(self) -> set:
        modes: set = set()
        if self._engine.app_cursor():
            modes.add(1)
        if self._engine.bracketed_paste():
            modes.add(2004)
        return modes

    def resize(self, lines: int | None = None, columns: int | None = None) -> None:
        self._engine.resize(columns or self.columns, lines or self.lines)


class NativeEngine:
    native = True

    def __init__(self, cols: int, rows: int, scrollback: int) -> None:
        assert rncli_native is not None
        self._vte = rncli_native.NativeVte(int(cols), int(rows), int(scrollback))
        self._revision = 0
        self._cursor_cache: tuple[int, int, bool] | None = None
        self.screen = _Screen(self)
        self.blank = BLANK

    def feed(self, data: bytes) -> bytes:
        self._revision += 1
        self._cursor_cache = None
        return bytes(self._vte.feed(data) or b"")

    def resize(self, cols: int, rows: int) -> None:
        self._revision += 1
        self._vte.resize(int(cols), int(rows))
        self._cursor_cache = None

    def set_cell_size(self, width: int, height: int) -> None:
        setter = getattr(self._vte, "set_cell_size", None)
        if callable(setter):
            setter(max(1, int(width)), max(1, int(height)))

    def columns(self) -> int:
        return int(self._vte.columns())

    def lines(self) -> int:
        return int(self._vte.lines())

    def history_len(self) -> int:
        return int(self._vte.history_len())

    def row(self, abs_row: int) -> list[Cell]:
        if abs_row < 0:
            return [BLANK] * self.columns()
        return unpack_row(self._vte.row(int(abs_row)))

    def row_view(self, abs_row: int) -> Sequence[Cell]:
        if abs_row < 0:
            return [BLANK] * self.columns()
        return NativeRow(self._vte.row(int(abs_row)))

    def take_damage(self) -> list[tuple[int, int, int]] | None:
        """Filas del viewport que han cambiado (None = toda la pantalla)."""
        damage = self._vte.take_damage()
        if damage is None:
            return None
        return [(int(line), int(left), int(right)) for line, left, right in damage]

    def cursor(self) -> tuple[int, int, bool]:
        if self._cursor_cache is None:
            x, y, hidden = self._vte.cursor()
            self._cursor_cache = (int(x), int(y), bool(hidden))
        return self._cursor_cache

    def app_cursor(self) -> bool:
        return bool(self._vte.app_cursor())

    def bracketed_paste(self) -> bool:
        return bool(self._vte.bracketed_paste())

    def mouse_tracking(self) -> bool:
        return bool(self._vte.mouse_tracking())

    def mouse_sgr(self) -> bool:
        return bool(self._vte.mouse_sgr())

    def title(self) -> str:
        return str(self._vte.title() or "")

    def take_bell(self) -> bool:
        return bool(self._vte.take_bell())


class PyteEngine:
    native = False

    def __init__(self, cols: int, rows: int, scrollback: int) -> None:
        import pyte

        self._pyte = pyte
        self.screen = pyte.HistoryScreen(int(cols), int(rows), history=int(scrollback), ratio=0.5)
        self._stream = pyte.ByteStream(self.screen)
        self.blank = pyte.screens.Char(" ")

    def feed(self, data: bytes) -> bytes:
        if data:
            self._stream.feed(data)
        return b""

    def resize(self, cols: int, rows: int) -> None:
        self.screen.resize(lines=int(rows), columns=int(cols))

    def set_cell_size(self, width: int, height: int) -> None:
        return None

    def columns(self) -> int:
        return int(self.screen.columns)

    def lines(self) -> int:
        return int(self.screen.lines)

    def history_len(self) -> int:
        return len(self.screen.history.top)

    def row(self, abs_row: int) -> list:
        cols = self.columns()
        if abs_row < 0:
            return [self.blank] * cols
        hist = self.screen.history.top
        hlen = len(hist)
        if abs_row < hlen:
            row = hist[abs_row]
            return [row.get(col, self.blank) for col in range(cols)]
        y = abs_row - hlen
        if 0 <= y < self.screen.lines:
            row = self.screen.buffer[y]
            return [row[col] for col in range(cols)]
        return [self.blank] * cols

    def row_view(self, abs_row: int) -> Sequence:
        return self.row(abs_row)

    def take_damage(self) -> list[tuple[int, int, int]]:
        """pyte ya marca las líneas sucias del viewport; las pasamos igual que Rust."""
        dirty = list(getattr(self.screen, "dirty", ()) or ())
        if dirty:
            self.screen.dirty.clear()
        cols = self.columns()
        return [(int(y), 0, cols - 1) for y in dirty if 0 <= y < self.screen.lines]

    def cursor(self) -> tuple[int, int, bool]:
        cur = self.screen.cursor
        return int(cur.x), int(cur.y), bool(cur.hidden)

    def app_cursor(self) -> bool:
        return 1 in getattr(self.screen, "mode", set())

    def bracketed_paste(self) -> bool:
        return 2004 in getattr(self.screen, "mode", set())

    def mouse_tracking(self) -> bool:
        # pyte desplaza los modos privados: DECSET ?1000h se guarda como 1000 << 5
        modes = set(getattr(self.screen, "mode", set()))
        return bool(modes & {(m << 5) for m in (1000, 1002, 1003)})

    def mouse_sgr(self) -> bool:
        return (1006 << 5) in set(getattr(self.screen, "mode", set()))

    def title(self) -> str:
        title = getattr(self.screen, "title", "") or ""
        return title if isinstance(title, str) else ""

    def take_bell(self) -> bool:
        if callable(getattr(self.screen, "bell", None)):
            return False
        if getattr(self.screen, "bell", False):
            self.screen.bell = False
            return True
        return False


def make_engine(cols: int, rows: int, scrollback: int):
    if NATIVE:
        try:
            return NativeEngine(cols, rows, scrollback)
        except Exception:
            pass
    return PyteEngine(cols, rows, scrollback)


def spawn_native_pty(argv: list[str], cwd: str, env: dict[str, str], cols: int, rows: int):
    if not NATIVE:
        return None
    return rncli_native.NativePty(list(argv), str(cwd), dict(env), int(cols), int(rows))
