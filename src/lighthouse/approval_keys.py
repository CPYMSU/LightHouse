from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
import sys

from prompt_toolkit.input import Input, create_input
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import create_output


_CANCEL_KEYS = {Keys.Escape, Keys.ControlC, Keys.ControlD, Keys.ControlZ}
_ESCAPE_DELAY = 0.05


async def _read_key(source: Input, allowed: frozenset[str]) -> str | None:
    loop = asyncio.get_running_loop()
    result: asyncio.Future[str | None] = loop.create_future()
    pending_escape: asyncio.TimerHandle | None = None

    def consume(read: Callable[[], list[KeyPress]]) -> None:
        if result.done():
            return
        try:
            keys = read()
            if source.closed:
                result.set_result(None)
                return
        except (EOFError, KeyboardInterrupt, OSError, ValueError):
            result.set_result(None)
            return
        for press in keys:
            if press.key in _CANCEL_KEYS:
                result.set_result(None)
                return
            if press.key in allowed:
                result.set_result(press.key)
                return

    def ready() -> None:
        nonlocal pending_escape
        if pending_escape is not None:
            pending_escape.cancel()
        consume(source.read_keys)
        if not result.done():
            # A lone VT Escape is buffered until we know it is not a multibyte key.
            pending_escape = loop.call_later(_ESCAPE_DELAY, consume, source.flush_keys)

    try:
        with source.raw_mode(), source.attach(ready):
            return await result
    finally:
        if pending_escape is not None:
            pending_escape.cancel()


def read_approval_key(choices: Collection[str]) -> str | None:
    """Read one offered digit from a terminal. Cancellation returns None."""
    allowed = frozenset(choices).intersection("0123456789")
    stdin, stdout = sys.stdin, sys.stdout
    if not allowed or stdin is None or stdout is None:
        return None
    try:
        if not stdin.isatty() or not stdout.isatty():
            return None
        source = create_input(stdin)
        output = create_output(stdout)
        output.enable_bracketed_paste()
        try:
            output.flush()
            return asyncio.run(_read_key(source, allowed))
        finally:
            output.disable_bracketed_paste()
            output.flush()
    except (EOFError, KeyboardInterrupt, OSError, ValueError):
        return None
