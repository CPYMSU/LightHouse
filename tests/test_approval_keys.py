import asyncio
from io import StringIO
from unittest.mock import Mock

from prompt_toolkit.input import create_pipe_input
import pytest

from lighthouse import approval_keys


def _send_keys(text):
    async def read(source):
        return await asyncio.wait_for(approval_keys._read_key(source, frozenset({"1", "2"})), timeout=2)

    with create_pipe_input() as source:
        source.send_text(text)
        return asyncio.run(read(source))


def test_number_is_read_without_enter():
    assert _send_keys("2") == "2"


@pytest.mark.parametrize("key", ["\x1b", "\x03", "\x04", "\x1a"])
def test_cancel_keys_return_no_approval(key):
    assert _send_keys(key) is None


def test_enter_unoffered_keys_and_bracketed_paste_do_not_authorize():
    assert _send_keys("\r\n9q\x1b[A\x1b[200~1\x1b[201~2") == "2"


def test_closed_input_returns_no_approval():
    async def read(source):
        return await asyncio.wait_for(approval_keys._read_key(source, frozenset({"1"})), timeout=2)

    with create_pipe_input() as source:
        source.close()
        assert asyncio.run(read(source)) is None


def test_redirected_input_cannot_supply_approval(monkeypatch):
    source = StringIO("1\n")
    monkeypatch.setattr(approval_keys.sys, "stdin", source)
    open_terminal = Mock(side_effect=AssertionError("redirected input cannot create a terminal reader"))
    monkeypatch.setattr(approval_keys, "create_input", open_terminal)
    assert approval_keys.read_approval_key({"1"}) is None
    assert source.tell() == 0
    open_terminal.assert_not_called()
