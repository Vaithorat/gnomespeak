"""Unit tests for the PTY wrapper. No test starts a real shell."""

import asyncio
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from vt import terminal


def test_dimensions_are_bounded_and_bad_values_use_default():
    assert terminal._bounded("120", 20, 240, 80) == 120
    assert terminal._bounded(999, 20, 240, 80) == 240
    assert terminal._bounded("bad", 20, 240, 80) == 80


def test_login_shell_requires_an_executable_absolute_path(monkeypatch):
    monkeypatch.setattr(
        terminal.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_shell="relative")
    )
    assert terminal.login_shell() == "/bin/sh"

    monkeypatch.setattr(
        terminal.pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_shell="/bin/fish")
    )
    monkeypatch.setattr(terminal.os, "access", lambda path, mode: path == "/bin/fish")
    assert terminal.login_shell() == "/bin/fish"


@pytest.mark.asyncio
async def test_start_attaches_configured_shell_to_pty_without_running_one(monkeypatch):
    process = SimpleNamespace(returncode=0, pid=41)
    process.wait = AsyncMock(return_value=0)
    calls = {}

    class Loop:
        def add_reader(self, fd, callback):
            calls["reader"] = (fd, callback)

        def remove_reader(self, fd):
            calls["removed"] = fd

    async def fake_spawn(*argv, **kwargs):
        calls["spawn"] = (argv, kwargs)
        return process

    monkeypatch.setattr(terminal.pty, "openpty", lambda: (10, 11))
    monkeypatch.setattr(terminal, "login_shell", lambda: "/bin/fish")
    monkeypatch.setattr(terminal.PtyTerminal, "_set_winsize",
                        lambda _self, fd, cols, rows: calls.update(size=(fd, cols, rows)))
    monkeypatch.setattr(terminal.asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr(terminal.asyncio, "get_running_loop", lambda: Loop())
    monkeypatch.setattr(terminal.os, "set_blocking",
                        lambda fd, value: calls.update(blocking=(fd, value)))
    monkeypatch.setattr(terminal.os, "close",
                        lambda fd: calls.setdefault("closed", []).append(fd))

    session = terminal.PtyTerminal(cols=100, rows=30)
    await session.start()

    argv, kwargs = calls["spawn"]
    assert argv == ("/bin/fish", "-i")
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == 11
    assert kwargs["start_new_session"] is True
    assert kwargs["env"]["TERM"] == "xterm-256color"
    assert calls["size"] == (11, 100, 30)
    assert calls["blocking"] == (10, False)
    assert calls["reader"][0] == 10
    assert calls["closed"] == [11]


@pytest.mark.asyncio
async def test_input_is_bounded_and_interrupt_is_ctrl_c(monkeypatch):
    writes = []
    monkeypatch.setattr(
        terminal.os, "write",
        lambda fd, data: writes.append((fd, bytes(data))) or len(data),
    )
    session = terminal.PtyTerminal()
    session.master_fd = 12

    assert await session.write("") is False
    assert await session.write("x" * (terminal.MAX_INPUT_BYTES + 1)) is False
    assert await session.write("hello") is True
    assert await session.interrupt() is True
    assert writes == [(12, b"hello"), (12, b"\x03")]


def test_resize_clamps_dimensions(monkeypatch):
    seen = []
    monkeypatch.setattr(
        terminal.PtyTerminal, "_set_winsize",
        lambda _self, fd, cols, rows: seen.append((fd, cols, rows)),
    )
    session = terminal.PtyTerminal()
    session.master_fd = 13

    session.resize(999, 1)

    assert (session.cols, session.rows) == (terminal.MAX_COLS, terminal.MIN_ROWS)
    assert seen == [(13, terminal.MAX_COLS, terminal.MIN_ROWS)]


@pytest.mark.asyncio
async def test_output_overflow_closes_instead_of_growing_without_bound(monkeypatch):
    session = terminal.PtyTerminal()
    session.master_fd = 14
    session._queued_bytes = terminal.MAX_QUEUED_OUTPUT
    session.close = AsyncMock()
    monkeypatch.setattr(terminal.os, "read", lambda fd, size: b"x")

    session._read_ready()
    warning = await session.read()
    eof = await session.read()
    await asyncio.sleep(0)

    assert b"output exceeded" in warning
    assert eof is None
    session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_terminates_the_whole_process_group(monkeypatch):
    process = SimpleNamespace(returncode=None, pid=1234)
    process.wait = AsyncMock(return_value=0)
    killed = []
    monkeypatch.setattr(
        terminal.os, "killpg", lambda pid, sig: killed.append((pid, sig))
    )
    monkeypatch.setattr(terminal.os, "close", lambda fd: None)

    session = terminal.PtyTerminal()
    session.master_fd = 15
    session.process = process
    await session.close()

    assert killed == [(1234, signal.SIGTERM)]
    process.wait.assert_awaited_once()
