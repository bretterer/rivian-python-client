"""Test BLE pairing, against a fake vehicle."""

from __future__ import annotations

import asyncio
import logging
import sys
import types
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock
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
        self.subscribed: list[str] = []
        self.events: list[str] = []
        self.callbacks: dict[str, Callable[[Any, bytearray], None]] = {}
        self.address = "AA:BB:CC:DD:EE:FF"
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
        if len(self.writes) == 1 and (reply := self.answer(data)) is not None:
            self.callbacks[ble.GEN2_NOTIFY_UUID](None, bytearray(reply))


@pytest.fixture
def vehicle(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeVehicle]:
    """Connect to a fake vehicle with the given services."""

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
    """The handshake runs, then the phone bonds (macOS bonds on its own)."""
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
    assert fake.events == [f"notify {ble.GEN2_NOTIFY_UUID}", *events]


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
        fake, PHONE_ID, VAS_VEHICLE_ID, VEHICLE_KEY, PRIVATE_KEY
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
