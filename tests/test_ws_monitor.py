"""Tests for `rivian.ws_monitor`."""

# pylint: disable=protected-access
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp import ClientWebSocketResponse, WSMsgType, web

from rivian import Rivian, ws_monitor
from rivian.ws_monitor import WebSocketMonitor


class FakeServer:
    """Web socket server that acks, ignores, pings or closes each connection."""

    def __init__(self) -> None:
        """Initialize the fake server."""
        self.close_reasons: list[str] = []
        self.close_code = 4000
        self.ack_before_close = False
        self.silent_connections = 0
        self.ping_connections = 0
        self.ping_once_connections = 0
        self.connections = 0
        self.next_on_subscribe = False
        self.error_on_subscribe = False
        # Set to hold the connection_ack until the event is set
        self.ack_gate: asyncio.Event | None = None
        # Messages received after the connection_ack
        self.received: list[dict[str, Any]] = []
        self.url = ""

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        """Handle a web socket connection."""
        ws = web.WebSocketResponse(protocols=("graphql-transport-ws",))
        await ws.prepare(request)
        self.connections += 1
        await ws.receive()  # connection_init
        if self.silent_connections:
            # Never send connection_ack; wait for the client to close
            self.silent_connections -= 1
            await ws.receive()
        elif self.ping_connections:
            # Never send connection_ack; send pings until the client closes
            self.ping_connections -= 1
            while not ws.closed:
                try:
                    msg = await ws.receive(timeout=0.2)
                except TimeoutError:
                    await ws.send_json({"type": "ping"})
                    continue
                if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED):
                    break
        elif self.ping_once_connections:
            # Never send connection_ack; send one ping, then wait for the client to close
            self.ping_once_connections -= 1
            await ws.send_json({"type": "ping"})
            await ws.receive()
        elif self.close_reasons:
            if self.ack_before_close:
                await ws.send_json({"type": "connection_ack"})
            await ws.close(
                code=self.close_code, message=self.close_reasons.pop(0).encode()
            )
        else:
            if self.ack_gate:
                await self.ack_gate.wait()
            await ws.send_json({"type": "connection_ack"})
            # Take subscribe requests until the client closes
            async for msg in ws:
                data = msg.json()
                self.received.append(data)
                if self.next_on_subscribe and data.get("type") == "subscribe":
                    await ws.send_json({"id": data["id"], "type": "next"})
                if self.error_on_subscribe and data.get("type") == "subscribe":
                    await ws.send_json(
                        {"id": data["id"], "type": "error", "payload": [{}]}
                    )
        return ws


# The monitor sleeps for what's left of a backoff, so allow for time passing
# between recording one and sleeping
BACKOFF_SLACK = 5


class BackoffSleeps:
    """Backoff delays requested by the monitor."""

    def __init__(self) -> None:
        """Initialize."""
        self.delays: list[float] = []
        self.skipped = 0.0  # total of the delays skipped, added to the monitor's clock
        self.hold = False
        self.release = asyncio.Event()


@pytest.fixture
async def server() -> AsyncIterator[FakeServer]:
    """Run a fake web socket server."""
    fake = FakeServer()
    app = web.Application()
    app.router.add_get("/", fake.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    fake.url = f"http://127.0.0.1:{port}/"
    yield fake
    await runner.cleanup()


@pytest.fixture
async def monitor(server: FakeServer) -> AsyncIterator[WebSocketMonitor]:
    """Create a web socket monitor connected to the fake server."""

    async def connection_init(ws: ClientWebSocketResponse[bool]) -> None:
        await ws.send_json({"type": "connection_init"})

    async with aiohttp.ClientSession() as session:
        account: Any = SimpleNamespace(_session=session, request_timeout=1)
        mon = WebSocketMonitor(account, server.url, connection_init)
        yield mon
        await mon.close()


@pytest.fixture
async def rivian(monitor: WebSocketMonitor) -> AsyncIterator[Rivian]:
    """Create a client that uses the monitor."""
    async with aiohttp.ClientSession() as session:
        client = Rivian(request_timeout=1, session=session)
        client._ws_monitor = monitor
        yield client


@pytest.fixture
def backoff() -> Iterator[BackoffSleeps]:
    """Record backoff delays instead of sleeping; wait for `release` if `hold`.

    The monitor's clock moves forward by each skipped delay, so the backoff passes.
    """
    sleeps = BackoffSleeps()
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        # Anything longer than the monitor's 1 second poll is a backoff
        if delay > 1:
            sleeps.delays.append(delay)
            if sleeps.hold:
                await sleeps.release.wait()
            sleeps.skipped += delay
            delay = 0
        await real_sleep(delay)

    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + sleeps.skipped)
    with (
        patch.object(ws_monitor.asyncio, "sleep", fake_sleep),
        patch.object(ws_monitor, "time", clock),
    ):
        yield sleeps


def add_subscription(monitor: WebSocketMonitor) -> None:
    """Give the monitor a subscription to resume, so it keeps reconnecting."""
    monitor._subscriptions["sub"] = (lambda _: None, {"query": "subscription"}, None)


async def wait_for(condition: Any, timeout: float = 5) -> None:
    """Wait for a condition to be true."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.05)


async def test_unauthenticated_stops_monitor(
    server: FakeServer, monitor: WebSocketMonitor
) -> None:
    """Test the monitor stops reconnecting when unauthenticated."""
    server.close_reasons = ["Unauthenticated"]
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    assert monitor.monitor
    await wait_for(monitor.monitor.done)
    assert server.connections == 1
    assert not monitor.connected


async def test_forbidden_stops_monitor(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Test the monitor stops reconnecting when the server closes as forbidden."""
    server.close_code = 4403
    server.close_reasons = ["Forbidden", "Forbidden"]
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    assert monitor.monitor
    await wait_for(monitor.monitor.done)
    assert server.connections == 1
    assert not monitor.connected
    assert rivian.ws_unauthenticated


async def test_forbidden_after_ack_reconnects(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Test the monitor reconnects when an acknowledged connection closes as forbidden."""
    server.close_code = 4403
    server.ack_before_close = True
    server.close_reasons = ["Forbidden"]
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: server.connections == 2 and monitor.connection_ack.is_set())
    assert monitor.connected
    assert monitor.monitor and not monitor.monitor.done()
    assert not rivian.ws_unauthenticated


async def test_rate_limited_backs_off_and_reconnects(
    server: FakeServer, monitor: WebSocketMonitor, backoff: BackoffSleeps
) -> None:
    """Test the monitor backs off and reconnects when rate limited."""
    server.close_reasons = ["Rate limited", "Rate limited"]
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: monitor.connection_ack.is_set())

    assert server.connections == 3
    assert monitor.connected
    assert monitor.monitor and not monitor.monitor.done()
    assert len(backoff.delays) == 2
    assert 30 - BACKOFF_SLACK <= backoff.delays[0] <= 60
    assert 60 - BACKOFF_SLACK <= backoff.delays[1] <= 90


async def test_unacknowledged_connection_backs_off_and_reconnects(
    server: FakeServer, monitor: WebSocketMonitor, backoff: BackoffSleeps
) -> None:
    """Test the monitor backs off when a connection is never acknowledged."""
    server.silent_connections = 2
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: monitor.connection_ack.is_set())

    assert server.connections == 3
    assert len(backoff.delays) == 2
    assert 30 - BACKOFF_SLACK <= backoff.delays[0] <= 60
    assert 60 - BACKOFF_SLACK <= backoff.delays[1] <= 90


async def test_messages_before_ack_do_not_extend_ack_timeout(
    server: FakeServer, monitor: WebSocketMonitor, backoff: BackoffSleeps
) -> None:
    """Test pings without connection_ack still lead to a backoff."""
    server.ping_connections = 1
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: monitor.connection_ack.is_set())

    assert server.connections == 2
    assert len(backoff.delays) == 1


async def test_ack_deadline_passed_while_handling_a_message(
    server: FakeServer, monitor: WebSocketMonitor, backoff: BackoffSleeps
) -> None:
    """Test the ack deadline still applies once it passes between two receives."""
    server.ping_once_connections = 1
    monitor._account.request_timeout = 0.2
    log_message = monitor._log_message

    def slow_log_message(message: Any, is_error: bool = False) -> None:
        # Handling the ping takes until after the ack deadline
        if getattr(message, "type", None) == WSMsgType.TEXT:
            time.sleep(0.3)
        log_message(message, is_error)

    with patch.object(monitor, "_log_message", slow_log_message):
        add_subscription(monitor)
        await monitor.new_connection(start_monitor=True)
        await wait_for(lambda: monitor.connection_ack.is_set())

    assert server.connections == 2
    assert len(backoff.delays) == 1


async def test_new_connection_is_not_acknowledged_yet(
    server: FakeServer, monitor: WebSocketMonitor
) -> None:
    """Test a new connection does not inherit the previous connection's ack."""
    await monitor.new_connection()
    await wait_for(lambda: monitor.connection_ack.is_set())

    server.silent_connections = 1
    await monitor.new_connection()

    assert not monitor.connection_ack.is_set()


async def test_subscribe_does_not_connect_during_backoff(
    server: FakeServer,
    monitor: WebSocketMonitor,
    rivian: Rivian,
    backoff: BackoffSleeps,
) -> None:
    """Test a new subscription does not open a connection while backing off."""
    server.close_reasons = ["Rate limited"]
    backoff.hold = True
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: len(backoff.delays) == 1)

    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None) is None
    assert server.connections == 1


async def test_subscribe_does_not_connect_before_backoff_starts(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Test a subscription does not connect when a backoff is pending."""
    monitor._start_backoff(ws_monitor.BACKOFF_RATE_LIMITED)

    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None) is None
    assert server.connections == 0


async def test_monitor_stops_with_nothing_subscribed(
    server: FakeServer, monitor: WebSocketMonitor, backoff: BackoffSleeps
) -> None:
    """Test a monitor with no subscriptions stops instead of reconnecting."""
    server.close_reasons = ["Rate limited"]
    await monitor.new_connection(start_monitor=True)
    assert monitor.monitor
    await wait_for(monitor.monitor.done)

    assert server.connections == 1
    assert backoff.delays == []  # nothing waited on
    assert monitor.backing_off  # but the next connection still waits


async def test_backoff_is_shared_by_key(server: FakeServer) -> None:
    """Test a new monitor waits out the backoff of another with the same key."""

    async def connection_init(ws: ClientWebSocketResponse[bool]) -> None:
        await ws.send_json({"type": "connection_init"})

    server.close_reasons = ["Rate limited"]
    async with aiohttp.ClientSession() as session:
        account: Any = SimpleNamespace(_session=session, request_timeout=1)
        first = WebSocketMonitor(account, server.url, connection_init, "session")
        await first.new_connection(start_monitor=True)
        assert first.monitor
        await wait_for(first.monitor.done)
        await first.close()

        second = WebSocketMonitor(account, server.url, connection_init, "session")
        other = WebSocketMonitor(account, server.url, connection_init, "other")
        try:
            assert second.backing_off
            assert (
                second.backoff_remaining
                >= ws_monitor.RATE_LIMIT_BACKOFF_MIN - BACKOFF_SLACK
            )
            assert not other.backing_off
        finally:
            WebSocketMonitor._shared_backoffs.clear()


async def test_failed_subscribe_logs_reason_and_closes(
    server: FakeServer,
    monitor: WebSocketMonitor,
    rivian: Rivian,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a failed subscription logs why and leaves nothing reconnecting."""
    server.silent_connections = 1

    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None) is None
    assert (
        "Unable to subscribe to id vehicle updates: the web socket connection was not "
        "acknowledged" in caplog.text
    )
    assert monitor.monitor and monitor.monitor.done()
    assert not monitor.connected


async def test_rate_limited_subscribe_fails_fast(
    server: FakeServer,
    monitor: WebSocketMonitor,
    rivian: Rivian,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a rate limit before the ack fails the subscribe without waiting it out."""
    server.close_reasons = ["Rate limited"]
    monitor._account.request_timeout = 10

    start = time.monotonic()
    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None) is None
    assert time.monotonic() - start < 2
    assert (
        "Unable to subscribe to id vehicle updates: the web socket connection was rate limited"
        in caplog.text
    )
    assert monitor.backing_off
    assert (
        rivian.ws_backoff_remaining >= ws_monitor.RATE_LIMIT_BACKOFF_MIN - BACKOFF_SLACK
    )
    assert rivian.ws_rate_limited
    # Expected while backing off, so a warning rather than an error
    assert [r.levelname for r in caplog.records if "Unable to" in r.message] == [
        "WARNING"
    ]


async def test_backoff_survives_close_after_failed_subscribe(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Test closing after a failed subscribe keeps its backoff for the next one."""
    server.silent_connections = 1

    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None) is None
    assert rivian.ws_backoff_remaining > 0
    assert not rivian.ws_rate_limited  # not acknowledged, rather than rate limited

    # The next subscribe doesn't connect until the backoff has passed
    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None) is None
    assert server.connections == 1

    monitor._backoff_state.retry_at = 0
    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    assert server.connections == 2
    assert rivian.ws_backoff_remaining == 0


async def test_unsubscribing_last_subscription_closes(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Test the connection closes with its last subscription, and reopens after."""
    first = await rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    second = await rivian.subscribe_for_parallax_messages("id", lambda _: None)
    assert first and second

    await first()
    assert monitor.connected
    await second()
    assert not monitor.connected
    assert monitor.monitor and monitor.monitor.done()

    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    assert monitor.connected
    assert server.connections == 2


async def test_simultaneous_subscribes_share_one_connection(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Subscribes started together on a closed web socket open one connection."""
    first, second = await asyncio.gather(
        rivian.subscribe_for_vehicle_updates("id", lambda _: None),
        rivian.subscribe_for_parallax_messages("id", lambda _: None),
    )

    assert first and second
    assert server.connections == 1
    assert len(monitor._subscriptions) == 2


@pytest.mark.parametrize("phase", ["before_closed", "after_closed"])
async def test_subscribe_while_closing_gets_a_working_connection(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian, phase: str
) -> None:
    """A subscribe started while the last unsubscribe closes the web socket works.

    It waits for the close, then gets its own connection, which the close can't
    cancel. aiohttp marks the socket closed partway through its close, after
    breaking the receiver out of receive() and before the close handshake.
    """
    unsubscribe = await rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    assert unsubscribe
    old_ws: Any = monitor.websocket
    gate = asyncio.Event()
    closing = asyncio.Event()
    if phase == "after_closed":
        # Hold the close handshake, when `closed` is already True
        real_close = old_ws._writer.close

        async def slow_close(*args: Any, **kwargs: Any) -> None:
            closing.set()
            await gate.wait()
            await real_close(*args, **kwargs)

        old_ws._writer.close = slow_close
    else:
        # Hold the close before `closed` is True
        real_ws_close = old_ws.close

        async def held_close(*args: Any, **kwargs: Any) -> bool:
            closing.set()
            await gate.wait()
            return await real_ws_close(*args, **kwargs)

        old_ws.close = held_close

    closer = asyncio.create_task(unsubscribe())
    await closing.wait()
    starting = asyncio.create_task(
        rivian.subscribe_for_parallax_messages("id", lambda _: None)
    )
    try:
        # Waiting for the close to finish, holding the connect lock
        await wait_for(rivian._ws_connect_lock.locked)
    finally:
        gate.set()
    await closer
    assert await starting

    # The new subscription is on a live connection with a receiver and monitor
    assert server.connections == 2
    assert monitor.connected
    assert monitor.websocket is not old_ws
    assert monitor._receiver_task and not monitor._receiver_task.done()
    assert monitor.monitor and not monitor.monitor.done()
    assert len(monitor._subscriptions) == 1


async def test_queued_new_connection_reuses_the_new_one(
    server: FakeServer, monitor: WebSocketMonitor
) -> None:
    """A connect that waited for another (e.g. the monitor's) uses its connection."""
    await asyncio.gather(monitor.new_connection(), monitor.new_connection())

    assert server.connections == 1
    assert monitor.connected


async def test_close_stops_a_stuck_reconnect(monitor: WebSocketMonitor) -> None:
    """Closing doesn't wait for a reconnect the monitor is stuck in."""
    connecting = asyncio.Event()

    async def hang(*_: Any, **__: Any) -> None:
        connecting.set()
        await asyncio.Event().wait()

    with patch.object(monitor._account._session, "ws_connect", hang):
        # As the monitor's own reconnect, which holds the lifecycle lock
        reconnect = asyncio.ensure_future(monitor.new_connection())
        monitor._monitor_task = reconnect
        await connecting.wait()
        try:
            async with asyncio.timeout(2):
                await monitor.close()
        finally:
            reconnect.cancel()

    assert reconnect.cancelled()


async def test_failing_callback_keeps_connection(
    server: FakeServer,
    monitor: WebSocketMonitor,
    rivian: Rivian,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a callback that raises doesn't lose the ack or back off."""
    server.next_on_subscribe = True
    calls = 0

    def callback(_: dict[str, Any]) -> None:
        nonlocal calls
        calls += 1
        raise ValueError("callback failed")

    assert await rivian.subscribe_for_vehicle_updates("id", callback)
    await wait_for(lambda: calls == 1)
    await asyncio.sleep(1.5)  # past the 1 second ack deadline

    assert "Error in a subscription callback" in caplog.text
    assert monitor.connection_ack.is_set()
    assert monitor.connected
    assert not monitor.backing_off
    assert server.connections == 1


async def test_backoff_does_not_block_an_open_connection(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Test a shared backoff only holds off new connections."""
    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    # As if another client on the same session was rate limited
    monitor._backoff_state.retry_at = time.monotonic() + 60

    assert await rivian.subscribe_for_parallax_messages("id", lambda _: None)
    assert server.connections == 1


async def test_backoff_pushed_back_while_waiting(
    server: FakeServer, monitor: WebSocketMonitor, backoff: BackoffSleeps
) -> None:
    """Test the monitor waits again if the backoff is pushed back meanwhile."""
    server.close_reasons = ["Rate limited"]
    backoff.hold = True
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: len(backoff.delays) == 1)

    # As if another client on the same session was rate limited meanwhile
    monitor._backoff_state.retry_at = ws_monitor.time.monotonic() + 100
    backoff.release.set()
    await wait_for(lambda: monitor.connection_ack.is_set())

    assert len(backoff.delays) == 2
    # The rest of the pushed-back backoff, after the first delay has passed
    assert backoff.delays[1] == pytest.approx(
        100 - backoff.delays[0], abs=BACKOFF_SLACK
    )
    assert server.connections == 2


async def test_unauthenticated_subscribe_reports_why(
    server: FakeServer,
    monitor: WebSocketMonitor,
    rivian: Rivian,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test an unauthenticated close is reported, without a backoff."""
    server.close_reasons = ["Unauthenticated"]

    assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None) is None
    assert (
        "Unable to subscribe to id vehicle updates: the web socket connection "
        "closed (Unauthenticated)" in caplog.text
    )
    assert [r.levelname for r in caplog.records if "Unable to" in r.message] == [
        "ERROR"
    ]
    assert rivian.ws_unauthenticated
    assert not rivian.ws_rate_limited
    assert rivian.ws_backoff_remaining == 0


async def test_rate_limited_is_shared_for_the_backoff(server: FakeServer) -> None:
    """Test a rate limit shows on every monitor for the session until it passes."""

    async def connection_init(ws: ClientWebSocketResponse[bool]) -> None:
        await ws.send_json({"type": "connection_init"})

    async with aiohttp.ClientSession() as session:
        account: Any = SimpleNamespace(_session=session, request_timeout=1)
        limited = WebSocketMonitor(account, server.url, connection_init, "session")
        healthy = WebSocketMonitor(account, server.url, connection_init, "session")
        try:
            limited._start_backoff(ws_monitor.BACKOFF_RATE_LIMITED)
            healthy._reset_backoff()  # as on receiving data

            # A new monitor for the session, as a client made for a retry
            new = WebSocketMonitor(account, server.url, connection_init, "session")
            assert limited.rate_limited
            assert healthy.rate_limited
            assert new.rate_limited

            limited._backoff_state.retry_at = 0  # the backoff has passed
            assert not new.rate_limited
        finally:
            WebSocketMonitor._shared_backoffs.clear()


async def test_shorter_backoff_does_not_cut_a_longer_one_short(
    server: FakeServer,
) -> None:
    """Test a later, shorter backoff keeps the session's longer rate limit."""

    async def connection_init(ws: ClientWebSocketResponse[bool]) -> None:
        await ws.send_json({"type": "connection_init"})

    async with aiohttp.ClientSession() as session:
        account: Any = SimpleNamespace(_session=session, request_timeout=1)
        limited = WebSocketMonitor(account, server.url, connection_init, "session")
        healthy = WebSocketMonitor(account, server.url, connection_init, "session")
        unacked = WebSocketMonitor(account, server.url, connection_init, "session")
        try:
            limited._backoff_state.attempt = 4  # rate limited several times over
            limited._start_backoff(ws_monitor.BACKOFF_RATE_LIMITED)
            remaining = limited.backoff_remaining
            healthy._reset_backoff()  # as on receiving data
            unacked._start_backoff(ws_monitor.BACKOFF_NOT_ACKNOWLEDGED)

            assert unacked.backoff_remaining == pytest.approx(remaining, abs=1)
            assert unacked.rate_limited
        finally:
            WebSocketMonitor._shared_backoffs.clear()


async def test_monitor_stops_when_the_session_closes(
    server: FakeServer, monitor: WebSocketMonitor, caplog: pytest.LogCaptureFixture
) -> None:
    """Test a closed HTTP session stops the monitor quietly instead of reconnecting."""
    add_subscription(monitor)
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: monitor.connection_ack.is_set())
    await monitor._account._session.close()
    assert monitor.monitor
    await wait_for(monitor.monitor.done)
    assert server.connections == 1
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


async def test_subscription_errors_reach_on_error(
    server: FakeServer, monitor: WebSocketMonitor
) -> None:
    """A subscription's error message goes to its on_error, if it has one."""
    server.error_on_subscribe = True
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: monitor.connection_ack.is_set())
    errors: list[dict[str, Any]] = []
    await monitor.start_subscription({"query": "a"}, lambda _: None, errors.append)
    await monitor.start_subscription({"query": "b"}, lambda _: None)
    await wait_for(lambda: errors)
    assert errors[0]["type"] == "error"
    assert monitor.connected


async def test_failing_on_error_keeps_connection(
    server: FakeServer,
    monitor: WebSocketMonitor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An on_error that raises is logged, and later messages still arrive."""
    server.error_on_subscribe = True
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: monitor.connection_ack.is_set())

    def failing(_: dict[str, Any]) -> None:
        raise ValueError("on_error failed")

    errors: list[dict[str, Any]] = []
    await monitor.start_subscription({"query": "a"}, lambda _: None, failing)
    await monitor.start_subscription({"query": "b"}, lambda _: None, errors.append)
    await wait_for(lambda: errors)

    assert "Error in a subscription callback" in caplog.text
    assert monitor.connected
    assert server.connections == 1


@pytest.mark.parametrize("keep_existing", [False, True])
@pytest.mark.parametrize("failure", ["send_error", "cancel"])
async def test_interrupted_subscribe_is_removed(
    server: FakeServer, monitor: WebSocketMonitor, failure: str, keep_existing: bool
) -> None:
    """A subscribe that fails or is cancelled while sending isn't resubscribed later.

    Only its own registration goes; closing an unused connection is the client's.
    """
    await monitor.new_connection(start_monitor=True)
    await wait_for(lambda: monitor.connection_ack.is_set())
    if keep_existing:
        add_subscription(monitor)
    existing = dict(monitor._subscriptions)
    sending = asyncio.Event()

    async def subscribe(*_: Any) -> None:
        sending.set()
        if failure == "send_error":
            raise ConnectionResetError("closing")
        await asyncio.Event().wait()

    with patch.object(monitor, "_subscribe", side_effect=subscribe):
        task = asyncio.create_task(monitor.start_subscription({}, lambda _: None))
        await sending.wait()
        if failure == "cancel":
            task.cancel()
        with pytest.raises(
            ConnectionResetError if failure == "send_error" else asyncio.CancelledError
        ):
            await task

    assert monitor._subscriptions == existing
    assert monitor.connected
    # The server is told the interrupted one is over, in case its subscribe got through
    await wait_for(lambda: any(m["type"] == "complete" for m in server.received))
    completed = [m["id"] for m in server.received if m["type"] == "complete"]
    assert len(completed) == 1
    assert completed[0] not in existing


@pytest.mark.parametrize("keep_existing", [False, True])
@pytest.mark.parametrize("failure", ["send_error", "cancel"])
async def test_interrupted_subscribe_closes_unused_connection(
    server: FakeServer,
    monitor: WebSocketMonitor,
    rivian: Rivian,
    failure: str,
    keep_existing: bool,
) -> None:
    """The client closes the connection when an interrupted subscribe leaves it unused."""
    if keep_existing:
        assert await rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    sending = asyncio.Event()

    async def subscribe(*_: Any) -> None:
        sending.set()
        if failure == "send_error":
            raise ConnectionResetError("closing")
        await asyncio.Event().wait()

    with patch.object(monitor, "_subscribe", side_effect=subscribe):
        task = asyncio.create_task(
            rivian.subscribe_for_parallax_messages("id", lambda _: None)
        )
        await sending.wait()
        if failure == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task is None

    assert len(monitor._subscriptions) == int(keep_existing)
    assert monitor.connected is keep_existing


async def test_cancelled_subscribe_before_ack_closes(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """A subscribe cancelled while waiting for the ack leaves nothing reconnecting."""
    server.silent_connections = 1
    task = asyncio.create_task(
        rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    )
    await wait_for(lambda: server.connections == 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not monitor.connected
    assert monitor.monitor and monitor.monitor.done()


async def test_cancelled_subscribe_keeps_another_waiting_for_the_ack(
    server: FakeServer, monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """Cancelling one of two subscribes waiting for the ack leaves the other working."""
    server.ack_gate = asyncio.Event()
    cancelled = asyncio.create_task(
        rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    )
    await wait_for(lambda: server.connections == 1)
    # Joins the connection the first opened, and waits for its ack too
    waiting = asyncio.create_task(
        rivian.subscribe_for_parallax_messages("id", lambda _: None)
    )
    await wait_for(lambda: rivian._starting_subscriptions == 2)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    server.ack_gate.set()

    assert await waiting
    assert monitor.connected
    assert len(monitor._subscriptions) == 1


@pytest.mark.parametrize(
    "subscribe",
    [
        lambda rivian, on_error: rivian.subscribe_for_vehicle_updates(
            "id", lambda _: None, {"gnssLocation"}, on_error=on_error
        ),
        lambda rivian, on_error: rivian.subscribe_for_departure_schedules(
            "id", lambda _: None, on_error=on_error
        ),
        lambda rivian, on_error: rivian.subscribe_for_parallax_messages(
            "id", lambda _: None, on_error=on_error
        ),
    ],
    ids=["vehicle updates", "departure schedules", "parallax messages"],
)
async def test_subscriptions_pass_errors_to_on_error(
    server: FakeServer, rivian: Rivian, subscribe: Any
) -> None:
    """A subscription's error, e.g. a field failing validation, reaches on_error."""
    server.error_on_subscribe = True
    errors: list[dict[str, Any]] = []

    assert await subscribe(rivian, errors.append)
    await wait_for(lambda: errors)

    assert errors[0]["type"] == "error"


@pytest.mark.parametrize("when", ["receiving", "resubscribing"])
async def test_connection_lost_closes_the_socket_quietly(
    monitor: WebSocketMonitor, caplog: pytest.LogCaptureFixture, when: str
) -> None:
    """A reset writing to a closing connection closes it, so the monitor reconnects.

    aiohttp answers pings while receiving, and resubscribing after a quiet minute
    sends too; either can fail once the connection is closing.
    """
    caplog.set_level(logging.DEBUG, logger=ws_monitor.__name__)
    reset = aiohttp.ClientConnectionResetError("Cannot write to closing transport")
    websocket = MagicMock(closed=False)

    async def close() -> bool:
        websocket.closed = True
        return True

    websocket.close = AsyncMock(side_effect=close)
    if when == "receiving":
        websocket.receive = AsyncMock(side_effect=reset)
    else:
        add_subscription(monitor)
        websocket.receive = AsyncMock(side_effect=TimeoutError)
        websocket.send_json = AsyncMock(side_effect=reset)
    monitor._ws = websocket
    monitor._connection_ack.set()

    task = asyncio.ensure_future(monitor._receiver())
    await asyncio.wait_for(task, 1)

    assert task.exception() is None
    assert "web socket connection lost" in caplog.text
    websocket.close.assert_awaited_once()
    assert not monitor.connected
    assert not monitor.connection_ack.is_set()
    assert monitor._closed.is_set()


async def test_connection_lost_while_resubscribing_after_reconnect(
    server: FakeServer, monitor: WebSocketMonitor
) -> None:
    """A reset while resubscribing after a reconnect closes it and reconnects again.

    The monitor resubscribes itself after reconnecting, outside the receiver, and
    used to stop for good when that failed.
    """
    server.close_code = 4403
    server.ack_before_close = True
    server.close_reasons = ["Forbidden"]
    add_subscription(monitor)
    resubscribe = monitor._resubscribe_all
    calls = 0
    failing: Any = None
    # a connection another caller opened while the resubscribe waited
    opened_meanwhile = MagicMock(closed=True, close=AsyncMock())

    async def failing_once() -> None:
        nonlocal calls, failing
        calls += 1
        if calls == 1:
            failing = monitor._ws
            monitor._ws = opened_meanwhile
            raise aiohttp.ClientConnectionResetError(
                "Cannot write to closing transport"
            )
        await resubscribe()

    with patch.object(monitor, "_resubscribe_all", failing_once):
        await monitor.new_connection(start_monitor=True)
        await wait_for(
            lambda: server.connections == 3 and monitor.connection_ack.is_set()
        )

    assert calls == 2
    assert monitor.connected
    assert monitor.monitor and not monitor.monitor.done()
    # the connection that failed was closed, not the one opened meanwhile
    assert failing.closed
    opened_meanwhile.close.assert_not_awaited()


async def test_failed_resubscribes_back_off_before_reconnecting(
    server: FakeServer, monitor: WebSocketMonitor, backoff: BackoffSleeps
) -> None:
    """A connection lost each time it resubscribes reconnects with a growing delay."""
    add_subscription(monitor)
    resubscribe = monitor._resubscribe_all
    calls = 0

    async def failing_three_times() -> None:
        nonlocal calls
        calls += 1
        if calls <= 3:
            raise aiohttp.ClientConnectionResetError(
                "Cannot write to closing transport"
            )
        await resubscribe()

    with patch.object(monitor, "_resubscribe_all", failing_three_times):
        await monitor.new_connection(start_monitor=True)
        await wait_for(monitor.connection_ack.is_set)
        assert monitor._ws
        await monitor._ws.close()
        await wait_for(
            lambda: calls == 4 and server.connections == 5 and monitor.connected
        )

    # 1, 2 and 4 seconds, each with up to a second of jitter
    assert len(backoff.delays) == 3
    for delay, base in zip(backoff.delays, (1, 2, 4), strict=True):
        assert base <= delay <= base + 1
    assert monitor.monitor and not monitor.monitor.done()


async def test_unsubscribe_on_a_closing_connection_still_closes(
    monitor: WebSocketMonitor, rivian: Rivian
) -> None:
    """A reset sending `complete` doesn't stop the last unsubscribe closing."""
    unsubscribe = await rivian.subscribe_for_vehicle_updates("id", lambda _: None)
    assert unsubscribe and monitor._ws
    reset = aiohttp.ClientConnectionResetError("Cannot write to closing transport")
    with patch.object(monitor._ws, "send_json", AsyncMock(side_effect=reset)):
        await unsubscribe()

    assert not monitor.connected
    assert monitor.monitor and monitor.monitor.done()
