"""Test BLE pairing, against a fake vehicle."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import sys
import types
from collections.abc import Callable
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock
from uuid import UUID

import pytest

from rivian import pairing
from rivian.proto import phone_key_pb2 as pb
from rivian.utils import get_secret_key

from .test_utils import PRIVATE_KEY, VEHICLE_KEY

# bleak is the `ble` extra, so stand in for it when it isn't installed
if "bleak" not in sys.modules:
    try:
        import bleak  # noqa: F401
    except ImportError:
        fake_bleak = types.ModuleType("bleak")
        fake_bleak.BleakClient = MagicMock  # type: ignore[attr-defined]
        fake_bleak.BleakScanner = MagicMock  # type: ignore[attr-defined]
        fake_bleak.BLEDevice = MagicMock  # type: ignore[attr-defined]
        sys.modules["bleak"] = fake_bleak
if "bleak_retry_connector" not in sys.modules:
    try:
        import bleak_retry_connector  # noqa: F401
    except ImportError:
        fake_connector = types.ModuleType("bleak_retry_connector")
        fake_connector.establish_connection = AsyncMock()  # type: ignore[attr-defined]
        sys.modules["bleak_retry_connector"] = fake_connector

from rivian import ble

PHONE_ID = "8b1f6a0e-2d4c-4c1e-9f6b-0a1b2c3d4e5f"
VAS_VEHICLE_ID = "0123456789abcdef0123456789abcdef"
SECRET = get_secret_key(PRIVATE_KEY, VEHICLE_KEY)


def _vehicle_reply(phone_auth: bytes, secret: bytes = SECRET) -> bytes:
    """Answer the phone's hello the way the vehicle does."""
    phone_nonce = (
        pb.MessageList.FromString(
            pb.Envelope.FromString(phone_auth).signed.message_list
        )
        .messages[0]
        .auth.credentials.nonce
    )
    vehicle_id = UUID(VAS_VEHICLE_ID).bytes
    message_list = pb.MessageList()
    message = message_list.messages.add()
    message.auth.credentials.id = vehicle_id
    message.auth.credentials.nonce = b"r" * 16
    serialized = message_list.SerializeToString()
    envelope = pb.Envelope()
    envelope.signed.message_list = serialized
    envelope.signed.seq = 7
    envelope.signed.signature.algorithm = 1
    envelope.signed.signature.mac = pairing._mac(
        secret, serialized, 7, vehicle_id, phone_nonce, b"r" * 16
    )
    return envelope.SerializeToString()


def _dropping(fake: Any, callback: Callable[[Any], None]) -> Callable[[Any], None]:
    """Mark the connection down before calling back, like the Bleak backends."""

    def dropped(client: Any) -> None:
        fake.is_connected = False
        callback(client)

    return dropped


class FakeVehicle:
    """A connected vehicle: its services, and what it answers."""

    def __init__(
        self,
        services: set[str],
        *,
        answer: Callable[[bytes], bytes | None] = _vehicle_reply,
    ) -> None:
        self.answer = answer
        self.writes: list[tuple[str, bytes]] = []
        self.responses: list[bool] = []
        self.subscribed: list[str] = []
        self.events: list[str] = []
        self.callbacks: dict[str, Callable[[Any, bytearray], None]] = {}
        self.address = "AA:BB:CC:DD:EE:FF"
        self.is_connected = True
        self.services = MagicMock()
        self.services.get_service.side_effect = lambda uuid: uuid in services or None
        self.services.get_characteristic.side_effect = lambda uuid: (
            uuid in services or None
        )
        self.pair = AsyncMock(side_effect=lambda: self.events.append("pair"))
        self.disconnect = AsyncMock()

    async def start_notify(self, uuid: str, callback) -> None:
        self.subscribed.append(uuid)
        self.events.append(f"notify {uuid}")
        self.callbacks[uuid] = callback

    async def write_gatt_char(self, uuid: str, data: bytes, response=False) -> None:
        self.writes.append((uuid, data))
        self.responses.append(response)
        self.events.append(f"write {uuid}")
        if len(self.writes) == 1 and (reply := self.answer(data)) is not None:
            self.callbacks[ble.GEN2_NOTIFY_UUID](None, bytearray(reply))


@pytest.fixture
def vehicle(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeVehicle]:
    """Connect to a fake vehicle with the given services."""

    # don't wait after bonding or before reconnecting
    monkeypatch.setattr(ble, "POST_BOND_HOLD", 0)
    monkeypatch.setattr(ble, "RECONNECT_DELAY", 0)

    def connect(services: set[str], **kwargs: Any) -> FakeVehicle:
        fake = FakeVehicle(services, **kwargs)
        monkeypatch.setattr(ble, "establish_connection", AsyncMock(return_value=fake))
        return fake

    return connect


def _pair(**kwargs: Any) -> bool:
    return asyncio.run(
        ble.pair_phone(
            MagicMock(), PHONE_ID, VAS_VEHICLE_ID, VEHICLE_KEY, PRIVATE_KEY, **kwargs
        )
    )


def test_vehicle_service_uuid() -> None:
    """A Gen 2 R1 or an R2 advertises its vas vehicle ID as a UUID."""
    assert (
        ble.vehicle_service_uuid(VAS_VEHICLE_ID)
        == "01234567-89ab-cdef-0123-456789abcdef"
    )


@pytest.mark.parametrize(
    ("system", "events"),
    [
        ("Linux", ["pair", f"notify {ble.GEN2_ENCRYPTED_NOTIFY_UUID}"]),
        ("Darwin", [f"notify {ble.GEN2_ENCRYPTED_NOTIFY_UUID}"]),
    ],
)
def test_pair_gen2(
    vehicle, monkeypatch: pytest.MonkeyPatch, system: str, events: list[str]
) -> None:
    """The handshake runs, then the phone bonds (macOS bonds on its own).

    Client info is sent before bonding: before pair() on Linux, and before the
    subscription that bonds on macOS.
    """
    monkeypatch.setattr(ble.platform, "system", lambda: system)
    fake = vehicle({ble.GEN2_PHONE_KEY_SERVICE_UUID})

    assert _pair(device_model="Home Assistant")

    (_, hello), (_, client_info) = fake.writes
    assert [uuid for uuid, _ in fake.writes] == [ble.GEN2_WRITE_UUID] * 2
    phone_nonce = (
        pb.MessageList.FromString(pb.Envelope.FromString(hello).signed.message_list)
        .messages[0]
        .auth.credentials.nonce
    )
    assert hello == pairing.build_phone_auth(SECRET, UUID(PHONE_ID).bytes, phone_nonce)
    assert client_info == pairing.build_client_info(
        SECRET, UUID(PHONE_ID).bytes, phone_nonce, b"r" * 16, "Home Assistant"
    )
    assert fake.events == [
        f"notify {ble.GEN2_NOTIFY_UUID}",
        f"write {ble.GEN2_WRITE_UUID}",  # hello
        f"write {ble.GEN2_WRITE_UUID}",  # client info
        *events,
    ]


def test_pair_gen2_writes_with_response(vehicle) -> None:
    """The hello and client info are written with response."""
    fake = vehicle({ble.GEN2_PHONE_KEY_SERVICE_UUID})
    assert _pair()
    assert fake.responses == [True, True]


def test_pair_gen2_default_model(vehicle) -> None:
    """Without a device model, the client's name is sent."""
    fake = vehicle({ble.GEN2_PHONE_KEY_SERVICE_UUID})
    assert _pair()
    assert ble.DEFAULT_DEVICE_MODEL.encode() in fake.writes[1][1]


def test_pair_gen2_wrong_key(vehicle, caplog: pytest.LogCaptureFixture) -> None:
    """A reply signed with another key stops pairing before client info is sent."""
    fake = vehicle(
        {ble.GEN2_PHONE_KEY_SERVICE_UUID},
        answer=lambda hello: _vehicle_reply(hello, b"k" * 32),
    )
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert len(fake.writes) == 1
    assert "isn't enrolled for this vehicle" in caplog.text
    fake.pair.assert_not_awaited()
    # a refusal isn't retried
    assert ble.establish_connection.await_count == 1


def test_pair_gen2_no_reply(
    vehicle, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without a reply, pairing gives up."""
    monkeypatch.setattr(ble, "GEN2_REPLY_TIMEOUT", 0.01)
    fake = vehicle({ble.GEN2_PHONE_KEY_SERVICE_UUID}, answer=lambda _: None)
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert len(fake.writes) == 1
    assert "didn't answer" in caplog.text


def test_pair_gen1(vehicle, monkeypatch: pytest.MonkeyPatch) -> None:
    """A vehicle with the Gen 1 characteristics gets the Gen 1 handshake."""
    gen1 = AsyncMock(return_value=True)
    monkeypatch.setattr(ble, "_pair_gen1", gen1)
    fake = vehicle({ble.PHONE_ID_VEHICLE_ID_UUID})
    assert _pair()
    gen1.assert_awaited_once_with(
        fake, PHONE_ID, VAS_VEHICLE_ID, VEHICLE_KEY, PRIVATE_KEY, bonded=ANY
    )


def test_pair_no_services(vehicle, caplog: pytest.LogCaptureFixture) -> None:
    """Without a phone key service, pairing fails and says why it may be missing."""
    vehicle(set())
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert "ESPHome Bluetooth proxy" in caplog.text


def test_pair_disconnects(vehicle) -> None:
    """The connection is closed whether pairing worked or not."""
    fake = vehicle({ble.GEN2_PHONE_KEY_SERVICE_UUID})
    assert _pair()
    fake.disconnect.assert_awaited_once()
    fake = vehicle(set())
    assert not _pair()
    fake.disconnect.assert_awaited_once()


def test_pair_connects_without_services_cache(vehicle) -> None:
    """The connection retries, and doesn't use services from an earlier one."""
    vehicle({ble.GEN2_PHONE_KEY_SERVICE_UUID})
    assert _pair()
    args, kwargs = ble.establish_connection.call_args
    assert args[0] is ble.BleakClient
    assert kwargs["use_services_cache"] is False


def test_pair_no_connection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Not reaching the vehicle fails pairing without anything to disconnect."""
    monkeypatch.setattr(
        ble, "establish_connection", AsyncMock(side_effect=TimeoutError())
    )
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert "Couldn't connect" in caplog.text


def test_find_phone_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Gen 1 R1s are found by name, Gen 2 R1s and R2s by their service UUID."""
    find = AsyncMock(return_value="device")
    monkeypatch.setattr(
        ble, "BleakScanner", types.SimpleNamespace(find_device_by_filter=find)
    )

    def advertisement(name: str | None, uuids: list[str]) -> Any:
        return types.SimpleNamespace(local_name=name, service_uuids=uuids)

    gen1 = advertisement(ble.DEVICE_LOCAL_NAME, [])
    gen2 = advertisement(None, [ble.vehicle_service_uuid(VAS_VEHICLE_ID)])
    other = advertisement("Other", ["0000180f-0000-1000-8000-00805f9b34fb"])

    assert asyncio.run(ble.find_phone_key(VAS_VEHICLE_ID)) == "device"
    match = find.call_args.args[0]
    assert [match(None, adv) for adv in (gen1, gen2, other)] == [True, True, False]

    asyncio.run(ble.find_phone_key())
    match = find.call_args.args[0]
    assert [match(None, adv) for adv in (gen1, gen2, other)] == [True, False, False]


@pytest.mark.parametrize(
    ("system", "events"),
    [
        ("Linux", ["pair", f"notify {ble.ACTIVE_ENTRY_CHARACTERISTIC_UUID}"]),
        ("Darwin", [f"notify {ble.ACTIVE_ENTRY_CHARACTERISTIC_UUID}"]),
    ],
)
def test_pair_gen1_subscribes_after_bonding(
    vehicle, monkeypatch: pytest.MonkeyPatch, system: str, events: list[str]
) -> None:
    """Like the Rivian app, a Gen 1 R1 is subscribed to once bonded."""
    monkeypatch.setattr(ble.platform, "system", lambda: system)
    fake = vehicle(set())
    replies = {
        ble.PHONE_ID_VEHICLE_ID_UUID: bytes.fromhex(VAS_VEHICLE_ID),
        ble.PHONE_NONCE_VEHICLE_NONCE_UUID: b"n" * 48,
    }

    async def write(uuid: str, data: bytes, response: bool = False) -> None:
        fake.callbacks[uuid](None, bytearray(replies[uuid]))

    fake.write_gatt_char = write

    assert asyncio.run(
        ble._pair_gen1(fake, PHONE_ID, VAS_VEHICLE_ID, VEHICLE_KEY, PRIVATE_KEY)
    )
    assert fake.events == [
        f"notify {ble.PHONE_ID_VEHICLE_ID_UUID}",
        f"notify {ble.PHONE_NONCE_VEHICLE_NONCE_UUID}",
        *events,
    ]


def test_pair_gen1_subscribe_failure_still_pairs(
    vehicle, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bond counts even if the vehicle refuses the subscription."""
    monkeypatch.setattr(ble.platform, "system", lambda: "Linux")
    fake = vehicle(set())
    replies = {
        ble.PHONE_ID_VEHICLE_ID_UUID: bytes.fromhex(VAS_VEHICLE_ID),
        ble.PHONE_NONCE_VEHICLE_NONCE_UUID: b"n" * 48,
    }
    start_notify = fake.start_notify

    async def notify(uuid: str, callback) -> None:
        if uuid == ble.ACTIVE_ENTRY_CHARACTERISTIC_UUID:
            raise RuntimeError("refused")
        await start_notify(uuid, callback)

    async def write(uuid: str, data: bytes, response: bool = False) -> None:
        fake.callbacks[uuid](None, bytearray(replies[uuid]))

    fake.start_notify = notify
    fake.write_gatt_char = write

    assert asyncio.run(
        ble._pair_gen1(fake, PHONE_ID, VAS_VEHICLE_ID, VEHICLE_KEY, PRIVATE_KEY)
    )
    fake.pair.assert_awaited_once()


class Gen1Vehicle(FakeVehicle):
    """A Gen 1 R1 that may drop the connection when sent the phone ID."""

    def __init__(self, *, drop: bool, vehicle_id: str = VAS_VEHICLE_ID) -> None:
        super().__init__({ble.PHONE_ID_VEHICLE_ID_UUID})
        self.drop = drop
        self.vehicle_id = vehicle_id
        self.disconnected_callback: Callable[[Any], None] | None = None
        self.raw_disconnected_callback: Callable[[Any], None] | None = None

    async def write_gatt_char(self, uuid: str, data: bytes, response=False) -> None:
        self.writes.append((uuid, data))
        if self.drop:
            # like through a proxy: the write hangs after the connection drops
            assert self.disconnected_callback
            self.disconnected_callback(self)
            await asyncio.Event().wait()
        reply = {
            ble.PHONE_ID_VEHICLE_ID_UUID: bytes.fromhex(
                self.vehicle_id.replace("-", "")
            ),
            ble.PHONE_NONCE_VEHICLE_NONCE_UUID: b"n" * 48,
        }[uuid]
        self.callbacks[uuid](None, bytearray(reply))


@pytest.fixture
def gen1_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., list[Gen1Vehicle]]:
    """Connect to a Gen 1 R1 once per given vehicle, in order."""
    monkeypatch.setattr(ble, "POST_BOND_HOLD", 0)
    monkeypatch.setattr(ble, "RECONNECT_DELAY", 0)
    monkeypatch.setattr(ble.platform, "system", lambda: "Linux")

    def connections(*fakes: Gen1Vehicle) -> list[Gen1Vehicle]:
        remaining = list(fakes)

        async def connect(*args: Any, disconnected_callback, **kwargs: Any):
            fake = remaining.pop(0)
            fake.disconnected_callback = _dropping(fake, disconnected_callback)
            fake.raw_disconnected_callback = disconnected_callback
            return fake

        # a mock, to count connections: a retry past the given vehicles
        # would otherwise just fail like the attempt before it
        monkeypatch.setattr(ble, "establish_connection", AsyncMock(side_effect=connect))
        return list(fakes)

    return connections


def test_pair_reconnects_after_drop(gen1_connections) -> None:
    """Like the Rivian app, a connection dropped mid-handshake is reconnected."""
    first, second = gen1_connections(Gen1Vehicle(drop=True), Gen1Vehicle(drop=False))
    assert _pair()
    assert len(first.writes) == 1
    first.disconnect.assert_awaited_once()
    second.pair.assert_awaited_once()


def test_pair_gives_up_after_drops(
    gen1_connections, caplog: pytest.LogCaptureFixture
) -> None:
    """Pairing fails once every attempt was dropped."""
    fakes = gen1_connections(
        *(Gen1Vehicle(drop=True) for _ in range(ble.PAIR_ATTEMPTS))
    )
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert all(len(fake.writes) == 1 for fake in fakes)
    assert caplog.text.count("reconnecting") == ble.PAIR_ATTEMPTS - 1
    assert (
        f"dropped the connection before pairing was done on all "
        f"{ble.PAIR_ATTEMPTS} attempts"
    ) in caplog.text


def test_pair_wrong_vehicle_not_retried(
    gen1_connections, caplog: pytest.LogCaptureFixture
) -> None:
    """A vehicle that isn't the one for this key isn't tried again."""
    (fake,) = gen1_connections(
        Gen1Vehicle(drop=False, vehicle_id="00000000-0000-0000-0000-000000000000")
    )
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert "incorrect vehicle id" in caplog.text
    fake.pair.assert_not_awaited()
    ble.establish_connection.assert_awaited_once()


def test_pair_failure_without_drop_not_retried(gen1_connections) -> None:
    """Failing while still connected, other than bonding, isn't retried."""
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))

    async def notify(uuid: str, callback) -> None:
        raise RuntimeError("refused")

    fake.start_notify = notify
    assert not _pair()
    fake.disconnect.assert_awaited_once()
    ble.establish_connection.assert_awaited_once()


def test_pair_retries_failed_bond(
    gen1_connections, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed bond is tried again on a new connection."""
    first, second = gen1_connections(Gen1Vehicle(drop=False), Gen1Vehicle(drop=False))
    first.pair = AsyncMock(side_effect=RuntimeError("error: 102"))
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert _pair()
    assert "couldn't bond (error: 102), reconnecting" in caplog.text
    second.pair.assert_awaited_once()


def test_pair_bounds_disconnect_after_drop(
    gen1_connections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing a dropped connection that stalls doesn't hold up the retry."""
    monkeypatch.setattr(ble, "DROPPED_DISCONNECT_TIMEOUT", 0.01)
    first, _ = gen1_connections(Gen1Vehicle(drop=True), Gen1Vehicle(drop=False))

    async def stall() -> None:
        await asyncio.Event().wait()

    first.disconnect = AsyncMock(side_effect=stall)
    assert _pair()


def test_pair_drop_after_bonding_still_pairs(
    gen1_connections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drop once bonded, while staying connected, doesn't undo pairing."""
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))

    async def hold() -> None:
        assert fake.disconnected_callback
        fake.disconnected_callback(fake)

    monkeypatch.setattr(ble, "_hold_after_bond", hold)
    assert _pair()
    fake.pair.assert_awaited_once()


def test_pair_drop_after_bond_before_subscribing_still_pairs(
    gen1_connections,
) -> None:
    """A drop once bonded, before the subscription that follows, still pairs."""
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))
    start_notify = fake.start_notify

    async def notify(uuid: str, callback) -> None:
        if uuid == ble.ACTIVE_ENTRY_CHARACTERISTIC_UUID:
            assert fake.disconnected_callback
            fake.disconnected_callback(fake)
            await asyncio.Event().wait()
        await start_notify(uuid, callback)

    fake.start_notify = notify
    assert _pair()
    fake.pair.assert_awaited_once()


def test_pair_ignores_disconnect_before_connected(
    gen1_connections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed connection attempt before the one returned isn't a drop."""
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))
    connect = ble.establish_connection

    async def connect_after_failed_attempt(*args: Any, disconnected_callback, **kw):
        disconnected_callback(MagicMock())
        return await connect(*args, disconnected_callback=disconnected_callback, **kw)

    monkeypatch.setattr(ble, "establish_connection", connect_after_failed_attempt)
    assert _pair()
    fake.pair.assert_awaited_once()


def test_pair_retries_when_not_connected(gen1_connections) -> None:
    """A connection that's already down when returned is tried again."""
    first, second = gen1_connections(Gen1Vehicle(drop=False), Gen1Vehicle(drop=False))
    first.is_connected = False
    assert _pair()
    assert not first.writes
    second.pair.assert_awaited_once()


def test_pair_retries_drop_during_service_discovery(
    gen1_connections, caplog: pytest.LogCaptureFixture
) -> None:
    """Services missing because the connection dropped are tried again."""
    first, second = gen1_connections(Gen1Vehicle(drop=False), Gen1Vehicle(drop=False))
    first.services.get_characteristic.side_effect = lambda uuid: None

    def lose_services(uuid: str) -> None:
        assert first.disconnected_callback
        first.disconnected_callback(first)

    first.services.get_service.side_effect = lose_services
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert _pair()
    assert "no phone key service" not in caplog.text
    second.pair.assert_awaited_once()


def test_pair_gen1_mac_retries_failed_bond(
    gen1_connections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On macOS, a failed bond through the subscription is tried again."""
    monkeypatch.setattr(ble.platform, "system", lambda: "Darwin")
    first, second = gen1_connections(Gen1Vehicle(drop=False), Gen1Vehicle(drop=False))
    start_notify = first.start_notify

    async def notify(uuid: str, callback) -> None:
        if uuid == ble.ACTIVE_ENTRY_CHARACTERISTIC_UUID:
            raise RuntimeError("insufficient authentication")
        await start_notify(uuid, callback)

    first.start_notify = notify
    assert _pair()
    assert f"notify {ble.ACTIVE_ENTRY_CHARACTERISTIC_UUID}" in second.events


def test_pair_gives_up_logs_last_reason(
    gen1_connections, caplog: pytest.LogCaptureFixture
) -> None:
    """Giving up says why the last attempt failed."""
    fakes = gen1_connections(
        *(Gen1Vehicle(drop=False) for _ in range(ble.PAIR_ATTEMPTS))
    )
    for fake in fakes:
        fake.pair = AsyncMock(side_effect=RuntimeError("error: 102"))
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert (
        f"couldn't bond (error: 102) on all {ble.PAIR_ATTEMPTS} attempts" in caplog.text
    )


def _gen2_connections(monkeypatch: pytest.MonkeyPatch, count: int) -> list[FakeVehicle]:
    """Connect to a new Gen 2 vehicle on each attempt, on Linux."""
    monkeypatch.setattr(ble, "POST_BOND_HOLD", 0)
    monkeypatch.setattr(ble, "RECONNECT_DELAY", 0)
    monkeypatch.setattr(ble.platform, "system", lambda: "Linux")
    fakes = [FakeVehicle({ble.GEN2_PHONE_KEY_SERVICE_UUID}) for _ in range(count)]
    remaining = list(fakes)

    async def connect(*args: Any, disconnected_callback, **kwargs: Any):
        fake = remaining.pop(0)
        fake.disconnected_callback = _dropping(fake, disconnected_callback)  # type: ignore[attr-defined]
        return fake

    monkeypatch.setattr(ble, "establish_connection", connect)
    return fakes


def test_pair_gen1_subscription_after_bond_times_out(
    gen1_connections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unanswered subscription once bonded doesn't hold up pairing."""
    monkeypatch.setattr(ble, "NOTIFICATION_TIMEOUT", 0.01)
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))
    start_notify = fake.start_notify

    async def notify(uuid: str, callback) -> None:
        if uuid == ble.ACTIVE_ENTRY_CHARACTERISTIC_UUID:
            await asyncio.Event().wait()
        await start_notify(uuid, callback)

    fake.start_notify = notify
    assert _pair()


def test_pair_gen2_drop_before_subscribing_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A Gen 2 drop once bonded, before subscribing, isn't paired or retried.

    Bonding again over the bond already made can fail.
    """
    (fake,) = _gen2_connections(monkeypatch, 1)
    start_notify = fake.start_notify

    async def notify(uuid: str, callback) -> None:
        if uuid == ble.GEN2_ENCRYPTED_NOTIFY_UUID:
            fake.disconnected_callback(fake)  # type: ignore[attr-defined]
            await asyncio.Event().wait()
        await start_notify(uuid, callback)

    fake.start_notify = notify
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    fake.pair.assert_awaited_once()
    assert "the connection dropped once bonded" in caplog.text
    assert "reconnecting" not in caplog.text


def test_pair_gen2_refused_subscription_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A Gen 2 subscription refused once bonded isn't retried."""
    (fake,) = _gen2_connections(monkeypatch, 1)
    start_notify = fake.start_notify

    async def notify(uuid: str, callback) -> None:
        if uuid == ble.GEN2_ENCRYPTED_NOTIFY_UUID:
            raise RuntimeError("refused")
        await start_notify(uuid, callback)

    fake.start_notify = notify
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert "subscribing once bonded failed (refused)" in caplog.text
    assert "reconnecting" not in caplog.text


def test_pair_ignores_late_disconnect_while_connected(gen1_connections) -> None:
    """A late disconnect event while this connection is still up isn't a drop."""
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))
    write = fake.write_gatt_char

    async def write_after_stale_event(uuid: str, data: bytes, response=False):
        if uuid == ble.PHONE_ID_VEHICLE_ID_UUID:
            # from an earlier connection attempt: this one stays connected
            assert fake.raw_disconnected_callback
            fake.raw_disconnected_callback(MagicMock())
            await asyncio.sleep(0.01)
        await write(uuid, data, response)

    fake.write_gatt_char = write_after_stale_event
    assert _pair()
    fake.pair.assert_awaited_once()


def test_cancel_swallows_only_the_tasks_cancellation() -> None:
    """Cancelling a task ends quietly, but being cancelled meanwhile isn't lost."""

    async def run() -> None:
        quiet = asyncio.ensure_future(asyncio.Event().wait())
        await asyncio.sleep(0)
        await ble._cancel(quiet)
        assert quiet.cancelled()

        unwound = asyncio.Event()

        async def slow_to_stop() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await unwound.wait()
                raise

        stubborn = asyncio.ensure_future(slow_to_stop())
        await asyncio.sleep(0)
        waiting = asyncio.ensure_future(ble._cancel(stubborn))
        await asyncio.sleep(0)
        waiting.cancel()
        await asyncio.sleep(0)
        unwound.set()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    asyncio.run(run())


def test_pair_cancelled_stops_handshake(gen1_connections) -> None:
    """Cancelling pairing while a write is in progress ends the handshake too."""
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))
    writing = asyncio.Event()
    handshake_ended = asyncio.Event()

    async def blocked_write(uuid: str, data: bytes, response=False) -> None:
        writing.set()
        try:
            await asyncio.Event().wait()
        finally:
            handshake_ended.set()

    fake.write_gatt_char = blocked_write

    async def run() -> None:
        pairing = asyncio.ensure_future(
            ble.pair_phone(
                MagicMock(), PHONE_ID, VAS_VEHICLE_ID, VEHICLE_KEY, PRIVATE_KEY
            )
        )
        started = asyncio.ensure_future(writing.wait())
        await asyncio.wait({started, pairing}, timeout=1)
        started.cancel()
        assert writing.is_set(), (
            f"pairing ended before the write: {pairing.result()}"
            if pairing.done()
            else "the write didn't start"
        )
        pairing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pairing
        assert handshake_ended.is_set()

    asyncio.run(run())


def test_pair_gen2_mac_failed_subscription_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On macOS a failed Gen 2 subscription may leave a bond, so it isn't retried."""
    (fake,) = _gen2_connections(monkeypatch, 1)
    monkeypatch.setattr(ble.platform, "system", lambda: "Darwin")
    start_notify = fake.start_notify

    async def notify(uuid: str, callback) -> None:
        if uuid == ble.GEN2_ENCRYPTED_NOTIFY_UUID:
            raise RuntimeError("pairing cancelled")
        await start_notify(uuid, callback)

    fake.start_notify = notify
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert "subscribing to bond failed (pairing cancelled)" in caplog.text
    assert "reconnecting" not in caplog.text
    fake.pair.assert_not_awaited()


def test_pair_stale_event_as_handshake_ends_still_holds(
    gen1_connections, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late disconnect event as the handshake ends doesn't skip the hold."""
    (fake,) = gen1_connections(Gen1Vehicle(drop=False))

    async def pair_with_stale_event() -> None:
        assert fake.raw_disconnected_callback
        fake.raw_disconnected_callback(MagicMock())

    fake.pair = AsyncMock(side_effect=pair_with_stale_event)
    hold = AsyncMock()
    monkeypatch.setattr(ble, "_hold_after_bond", hold)
    assert _pair()
    hold.assert_awaited_once()


def test_pair_gen2_failed_bond_not_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed Gen 2 bond may still have left one, so it isn't retried."""
    (fake,) = _gen2_connections(monkeypatch, 1)
    fake.pair = AsyncMock(side_effect=RuntimeError("error: 102"))
    with caplog.at_level(logging.DEBUG, logger="rivian.ble"):
        assert not _pair()
    assert "bonding failed (error: 102)" in caplog.text
    assert "reconnecting" not in caplog.text


def test_pair_gen2_bond_failing_as_link_drops_keeps_reason(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A Gen 2 bond failing as the link drops keeps its reason, and is read."""
    (fake,) = _gen2_connections(monkeypatch, 1)

    async def pair_dropping() -> None:
        fake.disconnected_callback(fake)  # type: ignore[attr-defined]
        raise RuntimeError("error: 102")

    fake.pair = AsyncMock(side_effect=pair_dropping)
    with caplog.at_level(logging.DEBUG):
        assert not _pair()
    assert "bonding failed (error: 102)" in caplog.text
    assert "never retrieved" not in caplog.text


def test_cancel_ignores_earlier_cancel_count() -> None:
    """A cancel count left from before doesn't make cancelling a task raise."""

    async def run() -> None:
        current = asyncio.current_task()
        assert current
        # a cancellation that was caught earlier, without uncancel()
        current.cancel()
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass
        assert current.cancelling()
        waiter = asyncio.ensure_future(asyncio.Event().wait())
        await asyncio.sleep(0)
        await ble._cancel(waiter)
        assert waiter.cancelled()

    asyncio.run(run())


def test_cancel_passes_on_cancel_despite_cleanup_error() -> None:
    """Being cancelled while waiting is passed on, even if the task's cleanup fails."""

    async def run() -> None:
        unwound = asyncio.Event()

        async def fails_to_stop() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                while not unwound.is_set():
                    with contextlib.suppress(asyncio.CancelledError):
                        await unwound.wait()
                raise RuntimeError("cleanup failed") from None

        stubborn = asyncio.ensure_future(fails_to_stop())
        await asyncio.sleep(0)
        waiting = asyncio.ensure_future(ble._cancel(stubborn))
        await asyncio.sleep(0)
        waiting.cancel()
        await asyncio.sleep(0)
        unwound.set()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert isinstance(stubborn.exception(), RuntimeError)

    asyncio.run(run())


def test_until_dropped_cancelled_reads_handshake_error() -> None:
    """A handshake error is read even when being cancelled skips the usual read."""
    errors: list[dict[str, Any]] = []

    async def run() -> None:
        asyncio.get_running_loop().set_exception_handler(
            lambda _, context: errors.append(context)
        )
        gate = asyncio.Event()

        async def handshake() -> bool:
            await gate.wait()
            raise RuntimeError("handshake failed")

        client = MagicMock(is_connected=True)
        events = [asyncio.Event() for _ in range(3)]
        running = asyncio.ensure_future(
            ble._until_dropped(handshake(), client, *events)
        )
        await asyncio.sleep(0)
        # the handshake fails as pairing is cancelled
        gate.set()
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        del running
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(run())
    assert not errors
