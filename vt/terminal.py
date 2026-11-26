"""A bounded PTY owned by one authenticated terminal WebSocket.

The shell is intentionally the current user's real interactive shell. Terminal
access is account-level code execution by definition; the security boundary is
the server endpoint that enables this class only for a paired full-access
device over verified HTTPS.
"""

import asyncio
import errno
import fcntl
import os
import pty
import pwd
import signal
import struct
import termios
from pathlib import Path

MAX_INPUT_BYTES = 4096
MAX_QUEUED_OUTPUT = 1024 * 1024
READ_SIZE = 16384
MIN_COLS = 20
MAX_COLS = 240
MIN_ROWS = 5
MAX_ROWS = 100


def _bounded(value, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def login_shell() -> str:
    """The service account's configured shell, with a conservative fallback."""
    try:
        candidate = pwd.getpwuid(os.getuid()).pw_shell
    except (KeyError, OSError):
        candidate = ""
    if candidate and os.path.isabs(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return "/bin/sh"


class PtyTerminal:
    """One interactive shell and its non-blocking PTY master."""

    def __init__(self, cols: int = 80, rows: int = 24):
        self.cols = _bounded(cols, MIN_COLS, MAX_COLS, 80)
        self.rows = _bounded(rows, MIN_ROWS, MAX_ROWS, 24)
        self.master_fd: int | None = None
        self.process = None
        self._loop = None
        self._queue: asyncio.Queue = asyncio.Queue()
        self._queued_bytes = 0
        self._eof = False
        self._closing = False

    async def start(self) -> None:
        """Start the configured login shell attached to a fresh PTY."""
        master_fd, slave_fd = pty.openpty()
        try:
            self._set_winsize(slave_fd, self.cols, self.rows)
            env = os.environ.copy()
            env["TERM"] = "xterm-256color"
            env["COLORTERM"] = "truecolor"
            self.process = await asyncio.create_subprocess_exec(
                login_shell(),
                "-i",
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=str(Path.home()),
                env=env,
                start_new_session=True,
            )
        except Exception:
            os.close(master_fd)
            os.close(slave_fd)
            raise
        os.close(slave_fd)
        self.master_fd = master_fd
        self._loop = asyncio.get_running_loop()
        try:
            os.set_blocking(master_fd, False)
            self._loop.add_reader(master_fd, self._read_ready)
        except Exception:
            await self.close()
            raise

    @staticmethod
    def _set_winsize(fd: int, cols: int, rows: int) -> None:
        size = struct.pack("HHHH", rows, cols, 0, 0)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, size)

    def _read_ready(self) -> None:
        if self.master_fd is None:
            return
        try:
            data = os.read(self.master_fd, READ_SIZE)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno not in (errno.EIO, errno.EBADF):
                self._queue_output(f"\r\nTerminal read failed: {exc}\r\n".encode())
            self._finish_output()
            return
        if not data:
            self._finish_output()
            return
        if self._queued_bytes + len(data) > MAX_QUEUED_OUTPUT:
            while not self._queue.empty():
                try:
                    self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            self._queued_bytes = 0
            self._queue_output(
                b"\r\n[Terminal closed: output exceeded the 1 MiB buffer.]\r\n"
            )
            self._finish_output()
            asyncio.create_task(self.close())
            return
        self._queue_output(data)

    def _queue_output(self, data: bytes) -> None:
        if self._eof:
            return
        self._queued_bytes += len(data)
        self._queue.put_nowait(data)

    def _finish_output(self) -> None:
        if self._eof:
            return
        self._eof = True
        if self._loop is not None and self.master_fd is not None:
            try:
                self._loop.remove_reader(self.master_fd)
            except (OSError, RuntimeError):
                pass
        self._queue.put_nowait(None)

    async def read(self) -> bytes | None:
        data = await self._queue.get()
        if data is not None:
            self._queued_bytes = max(0, self._queued_bytes - len(data))
        return data

    async def write(self, text: str) -> bool:
        """Write one bounded client input frame to the PTY."""
        if self.master_fd is None or self._closing:
            return False
        raw = str(text).encode("utf-8")
        if not raw or len(raw) > MAX_INPUT_BYTES:
            return False
        view = memoryview(raw)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 2.0
        while view:
            try:
                written = os.write(self.master_fd, view)
                view = view[written:]
            except BlockingIOError:
                if loop.time() >= deadline:
                    return False
                await asyncio.sleep(0.01)
            except (OSError, TypeError):
                return False
        return True

    async def interrupt(self) -> bool:
        """Deliver Ctrl+C through the terminal line discipline."""
        return await self.write("\x03")

    def resize(self, cols, rows) -> None:
        if self.master_fd is None or self._closing:
            return
        self.cols = _bounded(cols, MIN_COLS, MAX_COLS, self.cols)
        self.rows = _bounded(rows, MIN_ROWS, MAX_ROWS, self.rows)
        try:
            self._set_winsize(self.master_fd, self.cols, self.rows)
        except OSError:
            pass

    async def wait(self) -> int | None:
        if self.process is None:
            return None
        return await self.process.wait()

    async def close(self) -> None:
        """Close the PTY and terminate every process in this shell's group."""
        if self._closing:
            return
        self._closing = True
        self._finish_output()
        master_fd, self.master_fd = self.master_fd, None
        if master_fd is not None:
            try:
                os.close(master_fd)
            except OSError:
                pass
        if self.process is None or self.process.returncode is not None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(self.process.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await self.process.wait()
