# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""An expired SignalK token (HTTP 401) must trigger a new login, not endless
retries with the same token."""
from __future__ import annotations

import asyncio

import httpx  # type: ignore[import]
import pytest  # type: ignore[import]
import websockets  # type: ignore[import]
from websockets.datastructures import Headers  # type: ignore[import]
from websockets.http11 import Response  # type: ignore[import]

from yey.boats.simulator.engine import command_listener as cl  # type: ignore[import]
from yey.boats.simulator.engine import signalk_writer as sw  # type: ignore[import]


def _expired() -> Exception:
    return websockets.exceptions.InvalidStatus(Response(401, "Unauthorized", Headers()))


class _Socket:
    async def recv(self):
        return "hello"

    async def send(self, msg):
        pass

    async def close(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        raise asyncio.CancelledError  # ends run() once connected
        yield


def _mock_http(monkeypatch, handler):
    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda *a, **kw: real(*a, transport=httpx.MockTransport(handler), **kw))


async def _no_sleep(_):
    pass


def _writer():
    w = sw.SignalKWriter("localhost", 3000)
    w._credentials = ("admin", "pw")
    w._token = "old"
    return w


@pytest.mark.asyncio
async def test_writer_reconnect_logs_in_again_on_401(monkeypatch):
    uris: list[str] = []

    async def connect(uri):
        uris.append(uri)
        if uri.endswith("token=old"):
            raise _expired()
        return _Socket()

    _mock_http(monkeypatch, lambda _: httpx.Response(200, json={"token": "new"}))
    monkeypatch.setattr(sw.websockets, "connect", connect)
    monkeypatch.setattr(sw.asyncio, "sleep", _no_sleep)

    w = _writer()
    await asyncio.wait_for(w._reconnect_ws(), 2)

    assert w.token == "new"
    assert [u.rsplit("=", 1)[1] for u in uris] == ["old", "new"]


@pytest.mark.asyncio
async def test_writer_rest_put_logs_in_again_on_401(monkeypatch):
    seen: list[str] = []

    def handler(request):
        if request.url.path.endswith("/auth/login"):
            return httpx.Response(200, json={"token": "new"})
        seen.append(request.headers["Authorization"])
        return httpx.Response(401 if seen[-1] == "JWT old" else 200)

    _mock_http(monkeypatch, handler)
    await _writer().put_active_route("uuid", 1)

    assert seen == ["JWT old", "JWT new"]


@pytest.mark.asyncio
async def test_command_listener_logs_in_again_on_401(monkeypatch):
    uris: list[str] = []
    logins = 0

    def connect(uri):
        uris.append(uri)
        if uri.endswith("token=old"):
            raise _expired()
        return _Socket()

    async def login():
        nonlocal logins
        logins += 1
        if logins == 1:
            raise OSError("server still restarting")  # must not kill the listener
        return "new"

    monkeypatch.setattr(cl.websockets, "connect", connect)
    monkeypatch.setattr(cl.asyncio, "sleep", _no_sleep)
    listener = cl.CommandListener("localhost", 3000, "old", None, login)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(listener.run(), 2)

    assert [u.rsplit("=", 1)[1] for u in uris] == ["old", "old", "new"]
