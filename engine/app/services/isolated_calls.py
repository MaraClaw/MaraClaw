"""Run calls in a process of their own, for what can take all memory or never come back.

SQLite takes the memory for all its connections in a process from one limit, and looks at a time limit only between two
steps of a statement. A guest's database can use up the one and get stuck in the other, and nobody can end a thread. So
what the engine does with such a file for longer than a moment runs in a child process: with a limit of its own, and
killed when its time is up.
"""

import multiprocessing
import os
import shutil
import signal
import tempfile
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from math import ceil
from multiprocessing.connection import Connection
from multiprocessing.context import SpawnProcess
from socket import socketpair
from threading import Thread
from traceback import format_tb
from typing import Final, Self, cast, final

_START_SECONDS: Final = 60.0  # to import the code of a call, which takes about one
_END_SECONDS: Final = 5.0
_SPARE_SECONDS: Final = 5  # by which the child's own alarm comes after the engine's kill
_STOPPED_BY_OTHERS: Final = frozenset({-signal.SIGTERM, -signal.SIGINT, -signal.SIGHUP})
_WHOLE_IN_A_PIPE: Final = frozenset({"builtins", "sqlite3"})  # the modules whose exceptions arrive as they were

type _Pipe = Connection[object, object]


class LostCallError(Exception):
    """The process of a call died in it, or was killed because its time was up. A part of the call may be done."""


def _end_with_the_engine(folder: str) -> None:
    """Do not go on once the engine is gone: the next one may work on the same files, and then start the guest."""
    if (engine := multiprocessing.parent_process()) is not None:
        engine.join()
        shutil.rmtree(folder, ignore_errors=True)
        os._exit(1)


def _answer(call: Callable[[], object]) -> tuple[object, Exception | None]:
    try:
        return call(), None
    except Exception as error:
        if type(error).__module__ not in _WHOLE_IN_A_PIPE:
            return None, RuntimeError(f"A call in a process of its own ended with {type(error).__qualname__}")
        error.add_note(f"In a process of its own:\n{''.join(format_tb(error.__traceback__))}")
        return None, error


def _serve(pipe: _Pipe, folder: str) -> None:
    """Answer one call after the other, until the engine closes its end."""
    os.setsid()  # a Ctrl-C in the engine's terminal is for the engine, which has to find out what became of the call
    tempfile.tempdir = os.environ["SQLITE_TMPDIR"] = folder  # not TMPDIR, which the SQLite of macOS does not ask for
    Thread(target=_end_with_the_engine, args=(folder,), daemon=True).start()
    # The function of the first call. It comes only now: SQLite asks for its folder when something imports it, and never
    # again. What cannot be imported fails here, before a call can be lost.
    _ = pipe.recv()
    pipe.send(None)
    while True:
        try:
            seconds, call = cast("tuple[float, Callable[[], object]]", pipe.recv())
        except EOFError:
            return
        # It ends this process also inside a function that lets no other thread run, and without anybody to kill it.
        _ = signal.alarm(ceil(seconds) + _SPARE_SECONDS)
        pipe.send(_answer(call))
        _ = signal.alarm(0)


@dataclass(frozen=True, slots=True)
class _Child:
    process: SpawnProcess
    pipe: _Pipe

    def is_ready(self, function: object) -> bool:
        """Whether it has imported ``function`` and waits for a call."""
        try:
            self.pipe.send(function)
            return self.pipe.poll(_START_SECONDS) and self.pipe.recv() is None
        except EOFError, OSError:
            return False

    def wait(self) -> None:
        self.process.join(_END_SECONDS)
        if self.process.exitcode is None:
            self.process.kill()
            self.process.join(_END_SECONDS)
        if self.process.exitcode is None:  # it waits for a disk that does not answer
            raise ChildProcessError("The process of a call cannot be killed")
        self.process.close()


def _pipe() -> tuple[_Pipe, _Pipe]:
    """``multiprocessing.Pipe()``, whose ends have no type that says what goes through them."""
    ours, theirs = socketpair()
    return Connection(ours.detach()), Connection(theirs.detach())


@contextmanager
def _start(function: object) -> Generator[_Child]:
    """A process that waits for calls. At the end it is gone, with its temporary files."""
    ours, theirs = _pipe()
    with tempfile.TemporaryDirectory(prefix="maraclaw-call-") as folder, ours:
        process = multiprocessing.get_context("spawn").Process(target=_serve, args=(theirs, folder), daemon=True)
        with theirs:
            process.start()
        child = _Child(process, ours)
        try:
            if not child.is_ready(function):
                raise ChildProcessError("The process for a call did not start")
            yield child
        finally:
            ours.close()  # which ends one that waits for a call
            child.wait()


@final
class IsolatedCalls:
    """Runs one call after the other in one child process, which is started for the first and after one that was lost.

    Arguments and answers go through a pipe, so it must be possible to pickle them, and none is in the list of
    processes. The temporary files of a call are in a folder that goes with its process.
    """

    def __init__(self) -> None:
        self._child: _Child | None = None
        self._stack = ExitStack()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_error: object) -> None:
        self._end()

    def call[**P, T](self, seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        """What ``function`` returns, or the exception it raises; `LostCallError` when neither comes in ``seconds``.

        `ChildProcessError` says nothing about the call: no process could be started or ended, or somebody else stopped
        it, as they do when the whole engine stops.
        """
        child = self._child = self._child or self._stack.enter_context(_start(function))
        try:
            child.pipe.send((seconds, partial(function, *args, **kwargs)))
            in_time = child.pipe.poll(seconds)
            answer = cast("tuple[T, Exception | None]", child.pipe.recv()) if in_time else None
        except EOFError, OSError:  # as its end of the pipe closes with it
            in_time, answer = True, None
        if answer is None:
            raise self._lost(child, in_time=in_time)
        value, error = answer
        if error is not None:
            raise error
        return value

    def _lost(self, child: _Child, *, in_time: bool) -> Exception:
        if in_time:  # it is about to be gone
            child.process.join(_END_SECONDS)
        code = child.process.exitcode
        child.process.kill()
        self._end()
        if code in _STOPPED_BY_OTHERS:
            return ChildProcessError("Somebody stopped the process of a call")
        return LostCallError("its time was up" if code is None else f"its process ended with {code}")

    def _end(self) -> None:
        self._child = None
        self._stack.close()
