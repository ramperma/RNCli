"""Pruebas deterministas del bufer no bloqueante de PTY, sin lanzar procesos."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["RNCLI_PYTE"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QObject
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from rncli.pty_session import PtySession


class FakeNative:
    def __init__(self, chunks=(), write_limit=65536, block_second_write=False) -> None:
        self.chunks = list(chunks)
        self.write_limit = write_limit
        self.block_second_write = block_second_write
        self.write_calls = 0
        self.writes: list[bytes] = []

    def read(self, _size: int):
        return self.chunks.pop(0) if self.chunks else None

    def write(self, data: bytes) -> int:
        self.write_calls += 1
        if self.write_calls == 2 and self.block_second_write:
            raise BlockingIOError()
        chunk = bytes(data[: self.write_limit])
        self.writes.append(chunk)
        return len(chunk)


def bare_session(native: FakeNative) -> PtySession:
    session = PtySession.__new__(PtySession)
    QObject.__init__(session)
    session._native = native
    session._master = 1
    session._read_notifier = None
    session._write_notifier = None
    session._pending = bytearray()
    session._read_deferred = False
    session._read_timer = None
    session._dead = False
    session._reap_timer = None
    session._kill_timer = None
    return session


def main() -> int:
    app = QApplication([])
    failures: list[str] = []

    def check(condition: bool, description: str) -> None:
        print(f"[{'ok  ' if condition else 'FALLO'}] {description}")
        if not condition:
            failures.append(description)

    # Una lectura no puede monopolizar el event loop: 64 chunks y luego timer.
    native = FakeNative([b"x"] * 100)
    session = bare_session(native)
    received: list[bytes] = []
    session.dataReceived.connect(received.append)
    session._on_readable()
    check(len(received) == 64 and session._read_deferred, "la lectura se limita a 64 chunks")
    QTest.qWait(5)
    app.processEvents()
    check(sum(map(len, received)) == 100 and not session._read_deferred, "el timer reanuda la lectura")

    # Una escritura parcial seguida de EAGAIN conserva exactamente el resto.
    payload = b"abcdefghij" * 20
    native = FakeNative(write_limit=5, block_second_write=True)
    session = bare_session(native)
    session._pending += payload
    session._flush()
    check(bool(session._pending), "EAGAIN conserva datos pendientes")
    native.block_second_write = False
    session._flush()
    check(b"".join(native.writes) == payload and not session._pending, "la escritura parcial no duplica ni pierde bytes")

    # El borrado de prefijos no conserva memoryviews exportados.
    payload = bytes(range(256)) * 600
    native = FakeNative(write_limit=65536)
    session = bare_session(native)
    session._pending += payload
    session._flush()
    check(b"".join(native.writes) == payload and not session._pending, "la escritura por chunks libera memoryview")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
