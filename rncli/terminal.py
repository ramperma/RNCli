"""Widget de terminal: emula un VT100 (Rust/alacritty o pyte) y lo dibuja con QPainter."""

from __future__ import annotations

import math
import os
import re
import shlex
import unicodedata
from collections import OrderedDict
from collections.abc import Sequence

from PySide6.QtCore import QEvent, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QInputMethodEvent,
    QPainter,
    QPalette,
    QPixmap,
    QRegion,
)
from PySide6.QtWidgets import QApplication, QScrollBar, QWidget

from .theme import brighten, resolve_color, theme
from .vt_engine import Cell, make_engine

PAD_X = 6
PAD_Y = 4

#: CSI completo: ESC [ params intermediates final
CSI_RE = re.compile(rb"\x1b\[([0-9;:?<>=]*)([ -/]*)([@-~])")
#: Cuerpo de un CSI todavía incompleto (llega partido entre dos lecturas).
PARTIAL_CSI_RE = re.compile(rb"^[0-9;:?<>=[ -/]*$")
#: Prefijos privados que pyte interpreta mal (SGR, borrado de líneas...).
BAD_CSI_PREFIXES = (b">", b"<", b"=")

#: Teclas especiales -> secuencia ANSI (modo normal).
KEYS = {
    Qt.Key.Key_Return: b"\r",
    Qt.Key.Key_Enter: b"\r",
    Qt.Key.Key_Backspace: b"\x7f",
    Qt.Key.Key_Tab: b"\t",
    Qt.Key.Key_Escape: b"\x1b",
    Qt.Key.Key_Insert: b"\x1b[2~",
    Qt.Key.Key_Delete: b"\x1b[3~",
    Qt.Key.Key_PageUp: b"\x1b[5~",
    Qt.Key.Key_PageDown: b"\x1b[6~",
    Qt.Key.Key_Home: b"\x1b[H",
    Qt.Key.Key_End: b"\x1b[F",
    Qt.Key.Key_F1: b"\x1bOP",
    Qt.Key.Key_F2: b"\x1bOQ",
    Qt.Key.Key_F3: b"\x1bOR",
    Qt.Key.Key_F4: b"\x1bOS",
    Qt.Key.Key_F5: b"\x1b[15~",
    Qt.Key.Key_F6: b"\x1b[17~",
    Qt.Key.Key_F7: b"\x1b[18~",
    Qt.Key.Key_F8: b"\x1b[19~",
    Qt.Key.Key_F9: b"\x1b[20~",
    Qt.Key.Key_F10: b"\x1b[21~",
    Qt.Key.Key_F11: b"\x1b[23~",
    Qt.Key.Key_F12: b"\x1b[24~",
}

CURSOR_KEYS = {
    Qt.Key.Key_Up: "A",
    Qt.Key.Key_Down: "B",
    Qt.Key.Key_Right: "C",
    Qt.Key.Key_Left: "D",
    Qt.Key.Key_Home: "H",
    Qt.Key.Key_End: "F",
}

#: Teclas muertas (acentos agudo, grave, circunflejo, diéresis, etc.) y sus diacríticos
DEAD_KEYS = {
    Qt.Key.Key_Dead_Acute: ("\u0301", "´"),
    Qt.Key.Key_Dead_Grave: ("\u0300", "`"),
    Qt.Key.Key_Dead_Circumflex: ("\u0302", "^"),
    Qt.Key.Key_Dead_Tilde: ("\u0303", "~"),
    Qt.Key.Key_Dead_Diaeresis: ("\u0308", "¨"),
    Qt.Key.Key_Dead_Cedilla: ("\u0327", "¸"),
    Qt.Key.Key_Dead_Macron: ("\u0304", "¯"),
    Qt.Key.Key_Dead_Breve: ("\u0306", "˘"),
    Qt.Key.Key_Dead_Abovedot: ("\u0307", "˙"),
    Qt.Key.Key_Dead_Abovering: ("\u030a", "˚"),
    Qt.Key.Key_Dead_Doubleacute: ("\u030b", "˝"),
    Qt.Key.Key_Dead_Caron: ("\u030c", "ˇ"),
    Qt.Key.Key_Dead_Ogonek: ("\u0328", "˛"),
    Qt.Key.Key_Dead_Iota: ("\u0345", "ͺ"),
}


def compose_dead_key(dead_key: int, text: str) -> str:
    """Compone una tecla muerta con el texto del carácter recibido."""
    comb, spaced = DEAD_KEYS.get(dead_key, ("", ""))
    if not comb:
        return text
    if text == " ":
        return spaced
    if len(text) == 1 and len(unicodedata.normalize("NFD", text)) > 1:
        return text
    norm = unicodedata.normalize("NFC", text + comb)
    return norm if len(norm) == 1 else (spaced + text)


#: XTVERSION (CSI > Ps q). OpenCode/OpenTUI lo exige antes de pintar la TUI.
XTVERSION_RE = re.compile(rb"\x1b\[>(?:0)?q")
XTVERSION_REPLY = b"\x1bP>|rncli\x1b\\"


def capability_replies(data: bytes) -> bytes:
    """Respuestas a sondeos que alacritty no reenvía por PtyWrite."""
    if XTVERSION_RE.search(data):
        return XTVERSION_REPLY
    return b""

# Modificadores que no deben acompañar a Tab: Ctrl/Alt/Meta se los queda RNCli.
_NAV_MODS = (
    Qt.KeyboardModifier.ControlModifier
    | Qt.KeyboardModifier.AltModifier
    | Qt.KeyboardModifier.MetaModifier
)


def is_right_ctrl(event) -> bool:
    """Ctrl derecho, Host Key tipo VirtualBox.

    Códigos nativos por plataforma: X11 usa el keycode 105, Wayland el evdev 97
    y Windows el scan code extendido 284. El keysym 0xFFE4 cubre X11/Qt.
    """
    if event.key() != Qt.Key.Key_Control:
        return False
    if event.nativeScanCode() in (105, 97, 284):
        return True
    return event.nativeVirtualKey() in (65508, 0xFFE4)


def is_host_key(event, settings) -> bool:
    """True si la tecla libera el teclado hacia RNCli y no debe ir al agente.

    Escape nunca es Host Key: los agentes (vim, OpenCode, TUIs) la usan a cada
    instante y debe llegar siempre a la sesión. La tecla se elige en
    Ajustes → Tecla Host; por defecto Ctrl derecho, tipo VirtualBox.
    """
    mode = getattr(settings, "host_key", "right_ctrl")
    if mode == "caps_lock":
        return event.key() == Qt.Key.Key_CapsLock
    if mode == "menu":
        return event.key() == Qt.Key.Key_Menu
    if mode == "none":
        return False
    return is_right_ctrl(event)


def tab_sequence(event) -> bytes | None:
    """Tab / Shift+Tab para el agente. None si Ctrl/Alt/Meta deben quedársela RNCli."""
    if event.key() not in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
        return None
    if event.modifiers() & _NAV_MODS:
        return None
    reverse = event.key() == Qt.Key.Key_Backtab or bool(
        event.modifiers() & Qt.KeyboardModifier.ShiftModifier
    )
    return b"\x1b[Z" if reverse else b"\t"


def local_drop_paths(mime) -> list[str]:
    """Rutas locales existentes que vienen en un arrastre (explorador u otro)."""
    if mime is None or not mime.hasUrls():
        return []
    paths: list[str] = []
    for url in mime.urls():
        if not url.isLocalFile():
            continue
        path = os.path.realpath(os.path.expanduser(url.toLocalFile() or ""))
        if path and os.path.exists(path):
            paths.append(path)
    return list(dict.fromkeys(paths))


def split_drop_paths(paths: list[str]) -> tuple[list[str], list[str]]:
    """Separa archivos (imagen, PDF, texto…) de carpetas."""
    files: list[str] = []
    directories: list[str] = []
    for path in paths:
        if os.path.isfile(path):
            files.append(path)
        elif os.path.isdir(path):
            directories.append(path)
    return files, directories


def quote_drop_paths(paths: list[str]) -> str:
    return " ".join(shlex.quote(path) for path in paths if path)


class GlyphAtlas:
    """Caché de glifos ya rasterizados: un drawPixmap por celda en vez de drawText.

    QPainter.drawText con recorte por celda (lo que hace un terminal «clásico»)
    es de 4 a 6 veces más lento que copiar un mapa de bits: cada llamada vuelve a
    maquetar el glifo. Aquí cada (carácter, estilo, color) se rasteriza una sola
    vez en una celda del tamaño exacto y luego solo se copia. El resultado es
    idéntico (mismo tipo de letra, misma línea base, mismo recorte) porque la
    celda pequeña ya hace de recorte.
    """

    MAX_ENTRIES = 2000

    def __init__(self, widget: "TerminalWidget") -> None:
        self._widget = widget
        self._cache: OrderedDict[tuple, QPixmap] = OrderedDict()
        self._dpr = 0.0
        self._cell = (0, 0)

    def clear(self) -> None:
        self._cache.clear()

    def pixmap(
        self,
        glyph: str,
        font: QFont,
        color: QColor,
        style: int,
        *,
        color_key: int | None = None,
        metrics: tuple[float, tuple[int, int]] | None = None,
    ) -> QPixmap:
        # El pintado por corrida ya conoce estos valores; evitar repetir las
        # llamadas a Qt y QColor para cada carácter de la pantalla.
        if metrics is None:
            dpr = self._widget.devicePixelRatioF() or 1.0
            cell = (max(1, int(self._widget._cell_w)), max(1, int(self._widget._cell_h)))
        else:
            dpr, cell = metrics
        if dpr != self._dpr or cell != self._cell:
            # Otra densidad de pantalla u otro tamaño de celda: lo cacheado no vale.
            self._cache.clear()
            self._dpr, self._cell = dpr, cell
        if color_key is None:
            color_key = color.rgba()
        key = (glyph, style, color_key)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        pixmap = QPixmap(int(cell[0] * dpr), int(cell[1] * dpr))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setFont(font)
        painter.setPen(color)
        painter.drawText(QPointF(0, self._widget._ascent), glyph)
        painter.end()
        if len(self._cache) >= self.MAX_ENTRIES:
            self._cache.popitem(last=False)
        self._cache[key] = pixmap
        return pixmap


class TerminalWidget(QWidget):
    """Terminal con scrollback, selección, copiar/pegar y aviso de campana."""

    inputReady = Signal(bytes)      # el usuario tecleó algo
    focusReceived = Signal()
    userFocusReceived = Signal()
    hostKeyPressed = Signal()
    directoryDropped = Signal(str)
    filesDropped = Signal(list)
    restartRequested = Signal()
    bell = Signal()
    titleChanged = Signal(str)
    sizeChanged = Signal(int, int)

    def __init__(self, session, settings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.session = session
        self.settings = settings

        self._engine = make_engine(80, 24, int(settings.scrollback))
        self._screen = self._engine.screen
        self._scroll_offset = 0
        # MODO AGENTE (lo activa la ventana con la Host Key): los atajos fijos
        # de la terminal también se apagan y todas las teclas van a la sesión.
        self.agent_mode = False
        self._scrollbar: QScrollBar | None = None
        self._updating_scrollbar = False
        self._pending_dead_key: int | None = None
        self._xtversion_sent = False
        self._last_title = ""
        self._bell_pending = False
        self._raw_tail = b""
        # Caché de pintado: glifos rasterizados y filas del motor ya convertidas.
        # Se invalidan por daño (motor), cambio de tamaño o recorte del historial.
        self._atlas = GlyphAtlas(self)
        self._row_cache: OrderedDict[int, Sequence[Cell]] = OrderedDict()
        self._row_cache_cap = 0
        self._layout_size: tuple[int, int] | None = None
        self._history_watermark = 0
        self._cursor_mark: tuple[int, int, bool] | None = None
        self._scrollbar_state: tuple[int, int, int] | None = None

        self._sel_anchor: tuple[int, int] | None = None
        self._sel_focus: tuple[int, int] | None = None
        self._sel_press: tuple[int, int] | None = None
        self._sel_visible = False
        self._last_cursor: tuple[int, int] | None = None

        self._font = QFont(settings.font_family)
        self._font.setStyleHint(QFont.StyleHint.Monospace)
        self._font.setFixedPitch(True)
        self._font.setPointSizeF(max(6.0, float(settings.font_size)))
        self._recalc_fonts()

        self._palette = theme(settings.theme)
        self._bg_default = QColor(self._palette["bg"])
        self._fg_default = QColor(self._palette["fg"])
        self._cursor_color = QColor(self._palette["cursor"])
        self._selection_color = QColor(self._palette["selection"])
        self._fg_cache: dict = {}
        self._bg_cache: dict = {}
        self._apply_palette()

        self._cursor_on = True
        self._blink_timer = QTimer(self)
        self._blink_timer.setInterval(530)
        self._blink_timer.timeout.connect(self._blink)
        if settings.cursor_blink:
            self._blink_timer.start()

        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, True)
        self.setAutoFillBackground(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.IBeamCursor)
        self.setAcceptDrops(True)
        self.setMinimumSize(self._cell_w * 20 + 2 * PAD_X, self._cell_h * 5 + 2 * PAD_Y)
        self.setMouseTracking(True)

        # Campana: si pyte expone `bell` como método, lo interceptamos.
        if not self._engine.native and callable(getattr(self._screen, "bell", None)):
            self._screen.bell = self._emit_bell  # type: ignore[method-assign]

        session.dataReceived.connect(self._feed)

    # ------------------------------------------------------------------ tamaño
    @staticmethod
    def _apply_font_strategy(font: QFont) -> None:
        """Sin antialias LCD: al pintar celda a celda deja franjas azul/rojo."""
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setFixedPitch(True)
        font.setStyleStrategy(
            QFont.StyleStrategy.NoSubpixelAntialias | QFont.StyleStrategy.PreferMatch
        )

    def _recalc_fonts(self) -> None:
        self._apply_font_strategy(self._font)
        self._font_bold = QFont(self._font)
        self._font_bold.setBold(True)
        self._font_italic = QFont(self._font)
        self._font_italic.setItalic(True)
        self._font_bold_italic = QFont(self._font)
        self._font_bold_italic.setBold(True)
        self._font_bold_italic.setItalic(True)
        for variant in (self._font_bold, self._font_italic, self._font_bold_italic):
            self._apply_font_strategy(variant)
        metrics = QFontMetricsF(self._font)
        # Celdas con medidas enteras: si no, los repintados parciales dejan franjas.
        self._cell_w = float(max(1, math.ceil(metrics.horizontalAdvance("M"))))
        self._cell_h = float(max(1, math.ceil(metrics.height())))
        self._ascent = metrics.ascent()
        self._atlas.clear()
        self._row_cache_cap = max(64, 3 * int(self._engine.lines()))
        # Las TUI modernas (OpenCode/OpenTUI) preguntan el tamaño en píxeles.
        setter = getattr(self._engine, "set_cell_size", None)
        if callable(setter):
            setter(int(self._cell_w), int(self._cell_h))

    def set_font(self, family: str, size: int) -> None:
        self._font = QFont(family)
        self._font.setPointSizeF(max(6.0, float(size)))
        self._recalc_fonts()
        self._apply_size()
        self.update()

    def set_theme(self, name: str) -> None:
        self._palette = theme(name)
        self._bg_default = QColor(self._palette["bg"])
        self._fg_default = QColor(self._palette["fg"])
        self._cursor_color = QColor(self._palette["cursor"])
        self._selection_color = QColor(self._palette["selection"])
        self._fg_cache.clear()
        self._bg_cache.clear()
        self._atlas.clear()
        self._apply_palette()
        self.update()

    def _apply_palette(self) -> None:
        """El color de fondo del widget coincide con el tema (sin franjas negras)."""
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, self._bg_default)
        palette.setColor(QPalette.ColorRole.Base, self._bg_default)
        self.setPalette(palette)

    def _apply_size(self) -> bool:
        cols = max(2, int((self.width() - 2 * PAD_X) // self._cell_w))
        rows = max(2, int((self.height() - 2 * PAD_Y) // self._cell_h))
        requested = (cols, rows)
        engine_size = (self._engine.columns(), self._engine.lines())
        if requested == engine_size and requested == self._layout_size:
            return False
        if requested != engine_size:
            self._engine.resize(cols, rows)
            self.session.resize(cols, rows)
            self._scroll_offset = min(self._scroll_offset, self._history_len())
            # El reflujo cambia las filas: la caché de pintado ya no vale.
            self._row_cache.clear()
            self._row_cache_cap = max(64, 3 * int(rows))
            self._layout_size = requested
            self._sync_scrollbar()
            self.sizeChanged.emit(cols, rows)
            return True
        self._layout_size = requested
        self._sync_scrollbar()
        return False

    def resizeEvent(self, event) -> None:  # noqa: N802 (API Qt)
        super().resizeEvent(event)
        self._apply_size()
        # El splitter termina de asignar el tamaño después del resizeEvent.
        # Repintar en el siguiente ciclo evita que quede visible solo una parte
        # del contenido hasta que el usuario vuelva a escribir.
        QTimer.singleShot(0, self._refresh_after_resize)

    def _refresh_after_resize(self) -> None:
        if not self.isVisible():
            return
        self._apply_size()
        self.update()

    def refresh(self) -> None:
        """Repinta todo el búfer sin cambiar posición, foco ni contenido."""
        self.update()

    def refresh_layout(self) -> None:
        """Sincroniza filas/columnas después de que un splitter cambie de tamaño."""
        if self._apply_size():
            self.update()

    def sizeHint(self):  # noqa: N802
        from PySide6.QtCore import QSize

        return QSize(int(self._cell_w * 80 + 2 * PAD_X), int(self._cell_h * 24 + 2 * PAD_Y))

    def history_len(self) -> int:
        return self._history_len()

    def _history_len(self) -> int:
        return self._engine.history_len()

    # ------------------------------------------------------------------ entrada
    @staticmethod
    def sanitize(data: bytes, tail: bytes = b"") -> tuple[bytes, bytes]:
        """Quita secuencias CSI que pyte malinterpreta.

        Las TUI modernas envían peticiones con prefijo privado (por ejemplo
        ``ESC [ > 4 ; 1 m`` para modifyOtherKeys). pyte las trata como SGR y
        activa subrayado/negrita en toda la pantalla, así que las filtramos.
        Devuelve (datos_limpios, resto_incompleto).
        """
        if tail:
            data = tail + data
            tail = b""

        out = bytearray()
        pos = 0
        length = len(data)
        while pos < length:
            idx = data.find(b"\x1b[", pos)
            if idx < 0:
                chunk = data[pos:]
                if chunk.endswith(b"\x1b"):
                    tail = b"\x1b"
                    chunk = chunk[:-1]
                out += chunk
                break
            out += data[pos:idx]
            match = CSI_RE.match(data, idx)
            if match is None:
                pending = data[idx:]
                if len(pending) < 64 and PARTIAL_CSI_RE.match(pending[2:]):
                    tail = pending
                else:
                    out += b"\x1b["
                    pos = idx + 2
                    continue
                break
            pos = match.end()
            if match.group(1)[:1] in BAD_CSI_PREFIXES:
                continue
            out += match.group(0)
        return bytes(out), tail

    def _feed(self, data: bytes) -> None:
        before = self._history_len()
        if not self._engine.native:
            data, self._raw_tail = self.sanitize(data, self._raw_tail)
        if not data:
            return
        extra = b""
        if not self._xtversion_sent:
            extra = capability_replies(data)
            if extra:
                self._xtversion_sent = True
        try:
            replies = self._engine.feed(data)
        except Exception:
            return
        if replies:
            self.session.write(replies)
        if extra:
            # OpenTUI (OpenCode) ignora XTVERSION si llega en el mismo turno de
            # lectura que las demás respuestas; diferir un tick lo desbloquea.
            QTimer.singleShot(50, lambda e=extra: self._write_capability(e))
        grown = self._history_len() - before
        if self._scroll_offset > 0 and grown:
            # mantenemos a la vista el mismo contenido mientras llega salida nueva
            # (el historial también puede reducirse al entrar en pantalla alternativa)
            self._scroll_offset = max(0, min(self._history_len(), self._scroll_offset + grown))

        self._sync_scrollbar()

        if self._engine.take_bell():
            self._emit_bell()

        title = self._engine.title()
        if title and title != self._last_title:
            self._last_title = title
            self.titleChanged.emit(title)

        self._apply_damage()

    def _apply_damage(self) -> None:
        """Invalida solo las filas que el motor marcó como cambiadas y las repinta.

        El motor entrega el daño por línea del viewport (o «pantalla entera» tras
        un scroll). Así, mientras un agente escupe tokens, se repintan una o dos
        filas en vez de las ~45 de la pantalla completa.
        """
        history = self._history_len()
        if history < self._history_watermark:
            # El scrollback se recortó: los índices absolutos ya no valen.
            self._row_cache.clear()
        self._history_watermark = history

        take = getattr(self._engine, "take_damage", None)
        damage = take() if callable(take) else None
        if damage is None:
            self._cursor_mark = self._cursor_state()
            self._row_cache.clear()
            if self.isVisible():
                self.update()
            return

        visible = self.isVisible()
        base = history - self._scroll_offset
        lines = self._screen.lines
        columns = self._screen.columns
        cell_w = max(1, int(self._cell_w))
        cell_h = max(1, int(self._cell_h))

        touched: dict[int, tuple[int, int]] = {}
        for line, left, right in damage:
            row = history + int(line)
            self._row_cache.pop(row, None)
            if not visible or row < base or row >= base + lines:
                continue
            left = max(0, min(columns - 1, int(left)))
            right = max(left, min(columns - 1, int(right)))
            previous = touched.get(row)
            if previous is None:
                touched[row] = (left, right)
            else:
                touched[row] = (min(left, previous[0]), max(right, previous[1]))

        # Los dos motores pueden mover el cursor sin marcar sus celdas como
        # daño. Repintamos solo la celda vieja y la nueva, sin invalidar la fila.
        mark = self._cursor_state()
        if mark != self._cursor_mark:
            previous, self._cursor_mark = self._cursor_mark, mark
            for x, y, hidden in (mark, previous or (0, -1, True)):
                if hidden or not (0 <= y < lines):
                    continue
                row = base + y
                if not visible or not (base <= row < base + lines):
                    continue
                x = max(0, min(columns - 1, x))
                previous_range = touched.get(row)
                if previous_range is None:
                    touched[row] = (x, x)
                else:
                    touched[row] = (min(x, previous_range[0]), max(x, previous_range[1]))

        if visible and touched:
            pending: QRegion | None = None
            for row, (left, right) in touched.items():
                chunk = QRegion(
                    QRect(
                        int(PAD_X + left * cell_w),
                        int(PAD_Y + (row - base) * cell_h),
                        (right - left + 1) * cell_w,
                        cell_h,
                    )
                )
                pending = chunk if pending is None else pending.united(chunk)
            if pending is not None and not pending.isEmpty():
                self.update(pending)

    def feed_text(self, text: str) -> None:
        """Escribe texto generado por la propia aplicación en el búfer."""
        self._feed(text.replace("\n", "\r\n").encode("utf-8", "replace"))

    def _write_capability(self, data: bytes) -> None:
        if not data or self.session is None or not self.session.is_alive():
            return
        try:
            self.session.write(data)
        except OSError:
            return

    def _emit_bell(self) -> None:
        self.bell.emit()

    def _blink(self) -> None:
        if not self.hasFocus() or self._scroll_offset > 0:
            return
        self._cursor_on = not self._cursor_on
        rect = self._cursor_rect()
        if rect is not None:
            # Parpadear no cambia el contenido: basta con repintar la celda.
            self.update(rect)

    def _cursor_state(self) -> tuple[int, int, bool]:
        snapshot = getattr(self._screen.cursor, "snapshot", None)
        if callable(snapshot):
            return snapshot()
        cursor = self._screen.cursor
        return int(cursor.x), int(cursor.y), bool(cursor.hidden)

    def _cursor_rect(self) -> QRect | None:
        """Celda exacta del cursor, para repintados parciales (parpadeo)."""
        x, y, hidden = self._cursor_state()
        if hidden or self._scroll_offset != 0:
            return None
        if not (0 <= x < self._screen.columns and 0 <= y < self._screen.lines):
            return None
        cell_w = max(1, int(self._cell_w))
        cell_h = max(1, int(self._cell_h))
        return QRect(int(PAD_X + x * cell_w), int(PAD_Y + y * cell_h), cell_w, cell_h)

    # ------------------------------------------------------------------ teclado
    def _is_host_key(self, event) -> bool:
        return is_host_key(event, self.settings)

    def focusNextPrevChild(self, _next: bool) -> bool:  # noqa: N802
        """Tab no cambia el foco: cursor-agent y otras TUI la necesitan."""
        return False

    def event(self, event) -> bool:
        """Captura Tab/Backtab antes de que QWidget los use para cambiar el foco."""
        if event.type() == QEvent.Type.KeyPress:
            data = tab_sequence(event)
            if data is not None:
                self.send_special(data)
                event.accept()
                return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        mods = event.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        # VirtualBox-style Host Key: no se envía al agente; alterna el MODO AGENTE
        # (atajos del chasis apagados) o sale del MODO RNCli.
        if self._is_host_key(event):
            self.hostKeyPressed.emit()
            event.accept()
            return

        # Teclas modificadoras o bloqueadoras solas no cancelan el scroll ni se
        # envían a la sesión (Caps Lock y Menú solo valen como Host Key).
        if key in (
            Qt.Key.Key_Shift,
            Qt.Key.Key_Control,
            Qt.Key.Key_Alt,
            Qt.Key.Key_Meta,
            Qt.Key.Key_CapsLock,
            Qt.Key.Key_Menu,
        ):
            return

        # Teclas muertas (acentos, diéresis, etc.)
        if key in DEAD_KEYS:
            if self._pending_dead_key is not None:
                spaced = DEAD_KEYS.get(self._pending_dead_key, ("", ""))[1]
                if spaced:
                    self.session.write(spaced.encode("utf-8", "replace"))
            self._pending_dead_key = key
            event.accept()
            return

        if self._pending_dead_key is not None:
            dead = self._pending_dead_key
            self._pending_dead_key = None
            if key in (Qt.Key.Key_Backspace, Qt.Key.Key_Escape):
                event.accept()
                return
            text = event.text()
            if text and not (ctrl or alt):
                composed = compose_dead_key(dead, text)
                if self._scroll_offset:
                    self.scroll_to_bottom()
                data = composed.encode("utf-8", "replace")
                self.session.write(data)
                self.inputReady.emit(data)
                event.accept()
                return
            else:
                spaced = DEAD_KEYS.get(dead, ("", ""))[1]
                if spaced:
                    self.session.write(spaced.encode("utf-8", "replace"))

        # Atajos de la propia terminal (apagados en MODO AGENTE: van al agente)
        if not self.agent_mode:
            if ctrl and shift and key == Qt.Key.Key_C:
                self.copy_selection()
                return
            if ctrl and shift and key == Qt.Key.Key_V:
                self.paste()
                return
            if ctrl and shift and key == Qt.Key.Key_A:
                self.select_all()
                return

        # Navegación por el historial con teclado (Shift+PageUp, Shift+PageDown, etc.)
        if shift and not ctrl and not alt and not self.agent_mode:
            page = max(1, self._screen.lines - 2)
            if key == Qt.Key.Key_PageUp:
                self.scroll_by(page)
                return
            if key == Qt.Key.Key_PageDown:
                self.scroll_by(-page)
                return
            if key == Qt.Key.Key_Up:
                self.scroll_by(1)
                return
            if key == Qt.Key.Key_Down:
                self.scroll_by(-1)
                return
            if key == Qt.Key.Key_Home:
                self.scroll_to_top()
                return
            if key == Qt.Key.Key_End:
                self.scroll_to_bottom()
                return

        if self._scroll_offset:
            self.scroll_to_bottom()

        if not self.session.is_alive():
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.restartRequested.emit()
            return

        data = self._encode_key(event, key, ctrl, alt, shift)
        if data:
            self.session.write(data)
            self.inputReady.emit(data)

    def keyReleaseEvent(self, event) -> None:  # noqa: N802
        if self._is_host_key(event):
            event.accept()
            return
        super().keyReleaseEvent(event)

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:  # noqa: N802
        self._pending_dead_key = None
        text = event.commitString()
        if text:
            if self._scroll_offset:
                self.scroll_to_bottom()
            data = text.encode("utf-8", "replace")
            self.session.write(data)
            self.inputReady.emit(data)
        event.accept()

    def inputMethodQuery(self, query: Qt.InputMethodQuery) -> object:  # noqa: N802
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            cx, cy, _hidden = self._cursor_state()
            cell_w, cell_h = max(1, int(self._cell_w)), max(1, int(self._cell_h))
            return QRect(int(PAD_X + cx * cell_w), int(PAD_Y + cy * cell_h), cell_w, cell_h)
        if query == Qt.InputMethodQuery.ImFont:
            return self._font
        return super().inputMethodQuery(query)

    def _encode_key(self, event, key, ctrl: bool, alt: bool, shift: bool) -> bytes:
        app_cursor = 1 in getattr(self._screen, "mode", set())

        # VT100 reverse-tab (Shift+Tab), usado por Pi y por muchas TUI.
        if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab) and shift and not ctrl:
            seq = b"\x1b[Z"
            return b"\x1b" + seq if alt else seq

        if key in CURSOR_KEYS:
            letter = CURSOR_KEYS[key]
            if app_cursor and not ctrl:
                seq = f"\x1bO{letter}".encode()
            else:
                prefix = f"\x1b[1;{2 if shift else 1}" if shift else "\x1b["
                seq = prefix.encode() + letter.encode()
            return b"\x1b" + seq if alt else seq

        if key in KEYS and not ctrl:
            seq = KEYS[key]
            return b"\x1b" + seq if alt else seq

        if ctrl:
            if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
                code = key - Qt.Key.Key_A + 1
                seq = bytes([code])
                return b"\x1b" + seq if alt else seq
            if key in (Qt.Key.Key_Space, Qt.Key.Key_2, Qt.Key.Key_At):
                return b"\x1b\x00" if alt else b"\x00"
            if key in (Qt.Key.Key_BracketLeft, Qt.Key.Key_3):
                return b"\x1b\x1b" if alt else b"\x1b"
            if key in (Qt.Key.Key_Backslash, Qt.Key.Key_4):
                return b"\x1c"
            return b""

        text = event.text()
        if not text:
            return b""
        if text == "\r":
            return b"\r"
        data = text.encode("utf-8", "replace")
        return b"\x1b" + data if alt else data

    def send_special(self, data: bytes) -> None:
        """Envía una secuencia que Qt puede consumir antes de keyPressEvent."""
        if self.session.is_alive():
            self.session.write(data)
            self.inputReady.emit(data)

    # ------------------------------------------------------------------ portapapeles
    def copy_selection(self) -> None:
        text = self.selected_text()
        if text:
            QApplication.clipboard().setText(text)

    def paste(self) -> None:
        text = QApplication.clipboard().text()
        if text:
            self._write_pasted_text(text, broadcast=True)

    def insert_paths(self, paths: list[str]) -> None:
        """Pega rutas entrecomilladas en ESTE terminal (imagen, PDF, texto, cualquier archivo)."""
        existing = [
            os.path.realpath(path) for path in paths if path and os.path.exists(path)
        ]
        quoted = quote_drop_paths(existing)
        if quoted:
            self._write_pasted_text(quoted + " ", broadcast=False)

    def _write_pasted_text(self, text: str, *, broadcast: bool) -> None:
        if not self.session.is_alive() or not text:
            return
        text = text.replace("\r\n", "\r").replace("\n", "\r")
        bracketed = 2004 in getattr(self._screen, "mode", set())
        data = (f"\x1b[200~{text}\x1b[201~" if bracketed else text).encode("utf-8", "replace")
        self.session.write(data)
        if broadcast:
            self.inputReady.emit(data)

    def select_all(self) -> None:
        self._sel_anchor = (0, 0)
        self._sel_focus = (self._history_len() + self._screen.lines - 1, self._screen.columns - 1)
        self._sel_visible = True
        self.update()

    def _clear_selection(self) -> None:
        self._sel_anchor = None
        self._sel_focus = None
        self._sel_press = None
        self._sel_visible = False

    def _selection_rows(self) -> tuple[int, int]:
        if not self._sel_visible or self._sel_anchor is None or self._sel_focus is None:
            return (0, -1)
        start, end = sorted((self._sel_anchor, self._sel_focus))
        return start[0], end[0]

    def selected_text(self) -> str:
        if not self._sel_visible or self._sel_anchor is None or self._sel_focus is None:
            return ""
        start, end = sorted((self._sel_anchor, self._sel_focus))
        (r1, c1), (r2, c2) = start, end
        lines: list[str] = []
        columns = self._screen.columns
        for row in range(r1, r2 + 1):
            chars = self._row_abs(row)
            first = c1 if row == r1 else 0
            last = c2 if row == r2 else columns - 1
            first = max(0, min(columns - 1, first))
            last = max(first, min(columns - 1, last))
            text = "".join(
                (chars[col].data or "") for col in range(first, last + 1)
            )
            lines.append(text.rstrip())
        return "\n".join(lines)

    # ------------------------------------------------------------------ ratón
    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._blink_timer.stop()
        self._cursor_on = True
        self._pending_dead_key = None
        if event.button() == Qt.MouseButton.LeftButton:
            # Un clic para enfocar no es una selección: si pintamos esa celda
            # queda un cuadrado azul permanente en cada terminal.
            self._clear_selection()
            self._sel_press = self._cell_at(event.position().x(), event.position().y())
            self.update()
        elif event.button() == Qt.MouseButton.MiddleButton:
            self.paste()
        super().mousePressEvent(event)

    def _parent_pane(self):
        """Panel que contiene esta terminal (sin importar PaneWidget: ciclo de imports)."""
        widget = self.parent()
        while widget is not None:
            if callable(getattr(widget, "accept_pane_drag", None)):
                return widget
            widget = widget.parent()
        return None

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
            return
        pane = self._parent_pane()
        if pane is not None and pane.accept_pane_drag(event.mimeData()):
            event.acceptProposedAction()
            pane.show_pane_drop(self.mapTo(pane, event.position().toPoint()))
            return
        event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if local_drop_paths(event.mimeData()):
            event.acceptProposedAction()
            return
        pane = self._parent_pane()
        if pane is not None and pane.accept_pane_drag(event.mimeData()):
            event.acceptProposedAction()
            pane.show_pane_drop(self.mapTo(pane, event.position().toPoint()))
            return
        event.ignore()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        pane = self._parent_pane()
        if pane is not None:
            pane.set_drop_edge(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        files, directories = split_drop_paths(local_drop_paths(event.mimeData()))
        if files:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self.insert_paths(files)
            self.filesDropped.emit(files)
            event.acceptProposedAction()
            return
        if directories:
            self.directoryDropped.emit(directories[0])
            event.acceptProposedAction()
            return
        pane = self._parent_pane()
        if pane is not None and pane.accept_pane_drag(event.mimeData()):
            event.acceptProposedAction()
            pane.receive_pane_drop(self.mapTo(pane, event.position().toPoint()))
            return
        event.ignore()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if event.buttons() & Qt.MouseButton.LeftButton and self._sel_press is not None:
            cell = self._cell_at(event.position().x(), event.position().y())
            if cell is not None and cell != self._sel_press:
                self._sel_anchor = self._sel_press
                self._sel_focus = cell
                self._sel_visible = True
                self.update()
            elif cell == self._sel_press and self._sel_visible:
                self._sel_anchor = None
                self._sel_focus = None
                self._sel_visible = False
                self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._sel_press = None
            if self._sel_visible and self.settings.copy_on_select:
                self.copy_selection()
            if self.settings.cursor_blink:
                self._blink_timer.start()
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        cell = self._cell_at(event.position().x(), event.position().y())
        if cell is None:
            return
        row, col = cell
        chars = self._row_abs(row)
        text = [chars[c].data for c in range(self._screen.columns)]
        start = col
        while start > 0 and (text[start - 1].isalnum() or text[start - 1] in "._-/"):
            start -= 1
        end = col
        while end < self._screen.columns - 1 and (text[end + 1].isalnum() or text[end + 1] in "._-/"):
            end += 1
        self._sel_press = None
        self._sel_anchor = (row, start)
        self._sel_focus = (row, end)
        self._sel_visible = True
        self.update()

    def attach_scrollbar(self, scrollbar: QScrollBar) -> None:
        """Conecta una barra de desplazamiento vertical con la terminal."""
        self._scrollbar = scrollbar
        scrollbar.valueChanged.connect(self._on_scrollbar_value_changed)
        self._sync_scrollbar()

    def _on_scrollbar_value_changed(self, value: int) -> None:
        if self._updating_scrollbar:
            return
        limit = self._history_len()
        new_offset = max(0, min(limit, limit - value))
        if new_offset != self._scroll_offset:
            self._scroll_offset = new_offset
            self.update()

    def _sync_scrollbar(self) -> None:
        if self._scrollbar is None:
            return
        limit = self._history_len()
        lines = max(1, self._screen.lines)
        state = (limit, lines, self._scroll_offset)
        if state == self._scrollbar_state:
            return
        self._scrollbar_state = state
        self._updating_scrollbar = True
        try:
            self._scrollbar.setRange(0, limit)
            self._scrollbar.setPageStep(lines)
            self._scrollbar.setSingleStep(1)
            self._scrollbar.setValue(limit - self._scroll_offset)
            self._scrollbar.setEnabled(limit > 0)
        finally:
            self._updating_scrollbar = False

    def wheelEvent(self, event) -> None:  # noqa: N802
        delta = event.angleDelta().y()
        pixel_delta = event.pixelDelta().y()
        lines = 0
        notches = 0
        if delta != 0:
            # En ratón estándar: 120 unidades por paso -> ~3 líneas por muesca
            steps = delta / 120.0
            lines = int(steps * 3)
            if lines == 0:
                lines = 1 if delta > 0 else -1
            notches = (1 if delta > 0 else -1) * max(1, int(round(abs(steps))))
        elif pixel_delta != 0:
            # Touchpad de alta resolución
            lines = int(pixel_delta / max(1.0, self._cell_h))
            if lines == 0:
                lines = 1 if pixel_delta > 0 else -1
            notches = 1 if pixel_delta > 0 else -1

        if lines == 0:
            return

        # Si la aplicación pidió el ratón (OpenCode/OpenTUI en pantalla
        # alternativa), la rueda debe llegar a ella para que desplaze su
        # propio contenido; Shift+rueda sigue desplazando el historial de RNCli.
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        tracking = getattr(self._engine, "mouse_tracking", None)
        if not shift and callable(tracking) and tracking() and self.session.is_alive():
            self._send_wheel_to_session(event.position(), notches)
            event.accept()
            return

        self.scroll_by(lines)
        event.accept()

    def _send_wheel_to_session(self, pos, notches: int) -> None:
        """Reenvía la rueda a la TUI como secuencias de ratón (rueda arriba=64, abajo=65)."""
        cell = self._cell_at(pos.x(), pos.y())
        if cell is None:
            col, row, _hidden = self._cursor_state()
        else:
            col = cell[1]
            row = cell[0] - (self._history_len() - self._scroll_offset)
        col = max(0, min(self._screen.columns - 1, col))
        row = max(0, min(self._screen.lines - 1, row))
        code = 64 if notches > 0 else 65
        steps = min(abs(notches), 5)
        sgr = getattr(self._engine, "mouse_sgr", None)
        if callable(sgr) and sgr():
            seq = b"".join(
                f"\x1b[<{code};{col + 1};{row + 1}M\x1b[<{code};{col + 1};{row + 1}m".encode()
                for _ in range(steps)
            )
        else:
            seq = b"".join(b"\x1b[M" + bytes([code + 32, col + 33, row + 33]) for _ in range(steps))
        self.session.write(seq)
        self.inputReady.emit(seq)

    def scroll_by(self, lines: int) -> None:
        limit = self._history_len()
        new_offset = max(0, min(limit, self._scroll_offset + lines))
        if new_offset != self._scroll_offset:
            self._scroll_offset = new_offset
            self._sync_scrollbar()
            self.update()

    def scroll_to_top(self) -> None:
        limit = self._history_len()
        if self._scroll_offset != limit:
            self._scroll_offset = limit
            self._sync_scrollbar()
            self.update()

    def scroll_to_bottom(self) -> None:
        if self._scroll_offset:
            self._scroll_offset = 0
            self._sync_scrollbar()
            self.update()

    def _cell_at(self, x: float, y: float) -> tuple[int, int] | None:
        """Celda bajo el ratón, acotada al grid (así el arrastre al margen coge el final)."""
        if self._cell_w <= 0 or self._cell_h <= 0 or self._screen.columns < 1:
            return None
        col = int((x - PAD_X) // self._cell_w)
        row = int((y - PAD_Y) // self._cell_h)
        col = max(0, min(self._screen.columns - 1, col))
        row = max(0, min(self._screen.lines - 1, row))
        base = self._history_len() - self._scroll_offset
        return (base + row, col)

    # ------------------------------------------------------------------ pintado
    def _row_abs(self, abs_row: int) -> list:
        """Fila (histórica o viva) como lista de Char, una por columna."""
        return self._engine.row(abs_row)

    def _row_for_paint(self, abs_row: int) -> Sequence[Cell]:
        """Fila para pintar, reutilizando lo ya convertido si sigue valiendo.

        Las regiones parciales pueden convertir solo las celdas visitadas. Un
        repintado completo materializa la fila para no pagar ese overhead.
        `_paint_lazy` se establece en `paintEvent` sin cambiar esta firma:
        algunas pruebas y subclassings sustituyen este método sólo por fila.
        """
        lazy = getattr(self, "_paint_lazy", True)
        cached = self._row_cache.get(abs_row)
        if cached is not None:
            if not lazy and not isinstance(cached, list):
                cached = list(cached)
                self._row_cache[abs_row] = cached
            self._row_cache.move_to_end(abs_row)
            return cached
        row = self._engine.row_view(abs_row) if lazy else self._engine.row(abs_row)
        if len(self._row_cache) >= self._row_cache_cap:
            self._row_cache.popitem(last=False)
        self._row_cache[abs_row] = row
        return row

    def _fg(self, value, bold: bool, bright_variant: str | None) -> QColor:
        key = (value, bold)
        cached = self._fg_cache.get(key)
        if cached is not None:
            return cached
        if bold and bright_variant:
            color = QColor(self._palette.get(bright_variant, self._palette["fg"]))
        else:
            color = resolve_color(value, self._palette, "fg")
            if bold and value not in ("default", None) and str(value) not in self._palette:
                color = brighten(color)
        self._fg_cache[key] = color
        return color

    def _bg(self, value) -> QColor:
        key = value
        cached = self._bg_cache.get(key)
        if cached is not None:
            return cached
        color = resolve_color(value, self._palette, "bg")
        self._bg_cache[key] = color
        return color

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        pal = self._palette
        region = event.region()
        if region.isEmpty():
            region = QRegion(self.rect())
        bounds = region.boundingRect()
        painter.setClipRegion(region)
        painter.fillRect(bounds, self._bg_default)

        cell_w, cell_h = max(1, int(self._cell_w)), max(1, int(self._cell_h))
        columns = self._screen.columns
        lines = self._screen.lines
        # Repintado parcial: Qt puede pedir solo una región (parpadeo del cursor,
        # daño de una fila…). Se calcula qué celdas caen dentro y se pinta solo eso.
        base = self._history_len() - self._scroll_offset
        sel_rows = self._selection_rows()
        sel_start, sel_end = (
            sorted((self._sel_anchor, self._sel_focus))
            if self._sel_visible and self._sel_anchor and self._sel_focus
            else (None, None)
        )

        # QRegion puede contener rectángulos disjuntos: hay que recorrerlos
        # individualmente, no su rectángulo envolvente.
        for paint_rect in list(region) or [self.rect()]:
            first = max(0, int((paint_rect.top() - PAD_Y) // cell_h))
            last = min(lines - 1, int((paint_rect.bottom() - PAD_Y) // cell_h))
            first_col = max(0, int((paint_rect.left() - PAD_X) // cell_w))
            last_col = min(columns - 1, int((paint_rect.right() - PAD_X) // cell_w))
            if first > last or first_col > last_col:
                continue
            full_paint = paint_rect == self.rect()
            self._paint_lazy = not full_paint
            for row in range(first, last + 1):
                y = int(PAD_Y + row * cell_h)
                chars = self._row_for_paint(base + row)

                sel_from = sel_to = None
                if sel_start is not None and sel_rows[0] <= base + row <= sel_rows[1]:
                    c_from, c_to = 0, columns - 1
                    if base + row == sel_start[0]:
                        c_from = sel_start[1]
                    if base + row == sel_end[0]:
                        c_to = sel_end[1]
                    painter.fillRect(
                        QRect(int(PAD_X + c_from * cell_w), y, (c_to - c_from + 1) * cell_w, cell_h),
                        self._selection_color,
                    )
                    sel_from, sel_to = c_from, c_to

                run_text: list[str] = []
                run_x = 0
                run_pen = None
                x = int(PAD_X + first_col * cell_w)
                for col in range(first_col, last_col + 1):
                    ch = chars[col]
                    if ch.data == "":
                        x += cell_w
                        continue
                    # Las TUI (OpenCode) pintan con fondo propio: si no marcamos la
                    # selección en el trazo, ese fondo tapa el resaltado y parece
                    # que seleccionar no funciona.
                    selected = sel_from is not None and sel_from <= col <= sel_to
                    pen = (
                        ch.fg, ch.bg, ch.bold, ch.italics, ch.underscore, ch.strikethrough,
                        ch.reverse, selected,
                    )
                    if pen != run_pen:
                        self._flush_run(painter, run_text, run_x, y, run_pen)
                        run_text = []
                        run_pen = pen
                        run_x = x
                    run_text.append(ch.data if ch.data else " ")
                    x += cell_w
                self._flush_run(painter, run_text, run_x, y, run_pen)

        # Cursor: solo en el terminal con foco, y del tamaño exacto de la celda
        # para no dejar un pixel extra en la celda vecina.
        cursor_state = (
            self._cursor_state()
            if self.hasFocus() and self._cursor_on and self._scroll_offset == 0
            else None
        )
        if cursor_state is not None and not cursor_state[2]:
            cx, cy, _hidden = cursor_state
            if 0 <= cy < lines and 0 <= cx < columns:
                rect_cursor = QRect(int(PAD_X + cx * cell_w), int(PAD_Y + cy * cell_h), cell_w, cell_h)
                self._paint_lazy = True
                chars = self._row_for_paint(base + cy)
                char = chars[cx].data or " "
                painter.fillRect(rect_cursor, self._cursor_color)
                painter.setFont(self._font)
                painter.setPen(self._bg_default)
                painter.save()
                painter.setClipRect(rect_cursor, Qt.ClipOperation.IntersectClip)
                painter.drawText(QPointF(rect_cursor.x(), rect_cursor.y() + self._ascent), char)
                painter.restore()
                self._last_cursor = (cx, cy)

        if self._scroll_offset:
            label = f"  SCROLL -{self._scroll_offset}  "
            painter.setFont(self._font)
            fm = QFontMetricsF(self._font)
            w = fm.horizontalAdvance(label) + 8
            bar = QRect(int(self.width() - w - 8), int(self.height() - cell_h - 8), int(w), int(cell_h))
            painter.fillRect(bar, QColor(pal["selection"]))
            painter.setPen(QColor(pal["fg"]))
            painter.drawText(bar, Qt.AlignmentFlag.AlignCenter, label.strip())

        # Borde de foco
        if self.hasFocus():
            pen = painter.pen()
            pen.setColor(QColor(pal["accent"]))
            pen.setWidth(1)
            painter.setPen(pen)
            painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        painter.end()

    def _flush_run(self, painter: QPainter, text: list[str], x: float, y: float, pen) -> None:
        if not text or pen is None:
            return
        fg_value, bg_value, bold, italics, underscore, strikethrough, reverse, selected = pen
        bright = None
        if bold and isinstance(fg_value, str) and fg_value in self._palette and not fg_value.startswith("bright"):
            bright = "bright" + fg_value
        fg = self._fg(fg_value, bold, bright)
        bg = self._bg(bg_value)
        if reverse:
            fg, bg = (self._bg_default if bg_value == "default" else bg), (
                self._fg_default if fg_value == "default" else fg
            )
        content = "".join(text)
        cell_w = max(1, int(self._cell_w))
        cell_h = max(1, int(self._cell_h))
        origin_x = int(x)
        origin_y = int(y)

        if selected:
            # El fondo del resaltado gana al color propio de la celda: sin esto,
            # las TUI que pintan paneles con fondo (OpenCode) ocultan la selección.
            painter.fillRect(QRect(origin_x, origin_y, len(content) * cell_w, cell_h), self._selection_color)
        elif bg != self._bg_default or reverse:
            painter.fillRect(QRect(origin_x, origin_y, len(content) * cell_w, cell_h), bg)

        font, style = self._run_font(bold, italics)
        # Un blit por celda: el mapa de bits ya viene recortado a la celda, así que
        # el glifo no invade la vecina (lo que antes exigía clip por glifo). Los
        # espacios no tienen tinta: se saltan (el fondo ya está pintado).
        atlas = self._atlas
        atlas_metrics = None
        color_key = None
        for index, glyph in enumerate(content):
            if glyph == " ":
                continue
            if atlas_metrics is None:
                atlas_metrics = (
                    self.devicePixelRatioF() or 1.0,
                    (cell_w, cell_h),
                )
                color_key = fg.rgba()
            painter.drawPixmap(
                origin_x + index * cell_w,
                origin_y,
                atlas.pixmap(
                    glyph, font, fg, style, color_key=color_key, metrics=atlas_metrics
                ),
            )

        if underscore or strikethrough:
            pen_line = painter.pen()
            pen_line.setColor(fg)
            painter.setPen(pen_line)
            width = len(content) * cell_w
            if underscore:
                uy = origin_y + self._ascent + 2
                painter.drawLine(QPointF(origin_x, uy), QPointF(origin_x + width, uy))
            if strikethrough:
                sy = origin_y + self._ascent - cell_h * 0.28
                painter.drawLine(QPointF(origin_x, sy), QPointF(origin_x + width, sy))

    def _run_font(self, bold: bool, italics: bool) -> tuple[QFont, int]:
        """Fuente de una corrida y su identificador (para la clave del atlas)."""
        if bold and italics:
            return self._font_bold_italic, 3
        if bold:
            return self._font_bold, 1
        if italics:
            return self._font_italic, 2
        return self._font, 0

    # ------------------------------------------------------------------ foco
    def focusInEvent(self, event) -> None:  # noqa: N802
        super().focusInEvent(event)
        self._cursor_on = True
        if self.settings.cursor_blink:
            self._blink_timer.start()
        self.focusReceived.emit()
        if event.reason() == Qt.FocusReason.MouseFocusReason:
            self.userFocusReceived.emit()
        self.update()

    def focusOutEvent(self, event) -> None:  # noqa: N802
        super().focusOutEvent(event)
        self._blink_timer.stop()
        self._cursor_on = False
        self._last_cursor = None
        self._pending_dead_key = None
        self.update()
