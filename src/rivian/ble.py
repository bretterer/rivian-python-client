"""Rivian BLE handler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import platform
import secrets
from uuid import UUID

from .pairing import (
    PairingError,
    build_client_info,
    build_phone_auth,
    verify_vehicle_auth,
)
from .utils import generate_command_hmac, get_secret_key

_LOGGER = logging.getLogger(__name__)

try:
    from bleak import BleakClient, BleakScanner, BLEDevice  # type: ignore
    from bleak_retry_connector import establish_connection  # type: ignore
except ImportError:
    _LOGGER.error("Please install 'rivian-python-client[ble]' to use BLE features.")
    raise


# Gen 1 R1s advertise this name while in Set Up. Gen 2 R1s and R2s advertise no
# name, only their vehicle service UUID (`vehicle_service_uuid`).
DEVICE_LOCAL_NAME = "Rivian Phone Key"

ACTIVE_ENTRY_CHARACTERISTIC_UUID = "5249565F-4D4F-424B-4559-5F5752495445"
PHONE_ID_VEHICLE_ID_UUID = "AA49565A-4D4F-424B-4559-5F5752495445"
PHONE_NONCE_VEHICLE_NONCE_UUID = "E020A15D-E730-4B2C-908B-51DAF9D41E19"

# Phone key service of Gen 2 R1s and R2s, usable while the vehicle is in Set Up
# or once bonded
GEN2_PHONE_KEY_SERVICE_UUID = "72cddca3-ab00-4e94-bae5-868f93f8c6c0"
GEN2_WRITE_UUID = "0823da14-040b-4914-bf7c-450afa2850da"  # phone to vehicle
GEN2_NOTIFY_UUID = "29919a3c-a697-4a6f-bd3b-d14860cc9bce"  # vehicle to phone
# Needs an encrypted link: subscribing to it is what makes the phone bond
GEN2_ENCRYPTED_NOTIFY_UUID = "5eaa65c0-57ee-4cf4-a3d5-a4aae20cbb0b"

# Sent in the Gen 2 R1 and R2 handshake in place of a phone's device model
DEFAULT_DEVICE_MODEL = "rivian-python-client"

NOTIFICATION_TIMEOUT = 3.0
GEN2_REPLY_TIMEOUT = 8.0


def vehicle_service_uuid(vas_vehicle_id: str) -> str:
    """Return the service UUID a Gen 2 R1 or an R2 advertises: its vas vehicle ID."""
    return str(UUID(vas_vehicle_id))


class BleNotificationResponse:
    """BLE notification response helper."""

    def __init__(self) -> None:
        """Initialize the BLE notification response helper."""
        self.data: bytearray | None = None
        self.event = asyncio.Event()

    def notification_handler(self, _, notification_data: bytearray) -> None:
        """Notification handler."""
        self.data = notification_data
        self.event.set()

    async def wait(self, timeout: float | None = NOTIFICATION_TIMEOUT) -> bool:
        """Wait for the notification response."""
        return await asyncio.wait_for(self.event.wait(), timeout)


async def create_notification_handler(
    client: BleakClient, char_specifier: str
) -> BleNotificationResponse:
    """Create a notification handler."""
    response = BleNotificationResponse()
    await client.start_notify(char_specifier, response.notification_handler)
    return response


async def pair_phone(
    device: BLEDevice,
    phone_id: str,
    vas_vehicle_id: str,
    vehicle_key: str,
    private_key: str,
    *,
    device_model: str = DEFAULT_DEVICE_MODEL,
) -> bool:
    """Pair a phone locally via BLE.

    The phone must first be enrolled via `rivian.enroll_phone`, and the vehicle
    must be in Set Up for it. This finishes the process to enable cloud and local
    vehicle control. Gen 1 R1s are told apart from Gen 2 R1s and R2s by their
    services. `device_model` is sent to Gen 2 R1s and R2s in place of a phone's
    model.
    """
    _LOGGER.debug("Connecting to %s", device)
    client: BleakClient | None = None
    try:
        # Without the services cache: the phone key service is only there while
        # the vehicle is in Set Up, so services from an earlier connection may lack it
        client = await establish_connection(
            BleakClient,
            device,
            device.name or device.address,
            disconnected_callback=lambda _: _LOGGER.debug(
                "Disconnected from %s", device
            ),
            use_services_cache=False,
        )
        _LOGGER.debug("Connected to %s", device)
        services = client.services
        if services.get_service(GEN2_PHONE_KEY_SERVICE_UUID):
            return await _pair_gen2(
                client,
                phone_id,
                vas_vehicle_id,
                vehicle_key,
                private_key,
                device_model,
            )
        if services.get_characteristic(PHONE_ID_VEHICLE_ID_UUID):
            return await _pair_gen1(
                client, phone_id, vas_vehicle_id, vehicle_key, private_key
            )
        _LOGGER.debug(
            "%s has no phone key service. It's only there while the vehicle is "
            "in Set Up. On Linux, BlueZ shows no services at all for Gen 2 R1s "
            "and R2s, so pair through an ESPHome Bluetooth proxy instead",
            device,
        )
    except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
        _LOGGER.debug(
            "Couldn't connect to %s. "
            'Make sure you are in the correct vehicle and have selected "Set Up" for the appropriate key and try again'
            "%s",
            device,
            ("" if isinstance(ex, asyncio.TimeoutError) else f": {ex}"),
        )
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()
    return False


async def _pair_gen1(
    client: BleakClient,
    phone_id: str,
    vas_vehicle_id: str,
    vehicle_key: str,
    private_key: str,
) -> bool:
    """Pair with a Gen 1 R1."""
    vehicle_id_handler = await create_notification_handler(
        client, PHONE_ID_VEHICLE_ID_UUID
    )
    nonce_handler = await create_notification_handler(
        client, PHONE_NONCE_VEHICLE_NONCE_UUID
    )

    _LOGGER.debug("Validating id")
    await client.write_gatt_char(
        PHONE_ID_VEHICLE_ID_UUID, bytes.fromhex(phone_id.replace("-", ""))
    )
    await vehicle_id_handler.wait()

    assert vehicle_id_handler.data
    vehicle_id_response = vehicle_id_handler.data.hex()
    if vehicle_id_response != vas_vehicle_id.replace("-", ""):
        _LOGGER.debug(
            "Incorrect vehicle id: received %s, expected %s",
            vehicle_id_response,
            vas_vehicle_id,
        )
        return False

    _LOGGER.debug("Exchanging nonce")
    phone_nonce = secrets.token_bytes(16)
    hmac = generate_command_hmac(phone_nonce, vehicle_key, private_key)
    await client.write_gatt_char(PHONE_NONCE_VEHICLE_NONCE_UUID, phone_nonce + hmac)
    await nonce_handler.wait()

    # Vehicle is authenticated, trigger bonding
    _LOGGER.debug("Attempting to pair")
    if platform.system() == "Darwin":
        # Mac BLE API doesn't have an explicit way to trigger bonding
        # Instead, enable notification on protected characteristic to trigger bonding manually
        await client.start_notify(ACTIVE_ENTRY_CHARACTERISTIC_UUID, lambda _, __: None)
    else:
        await client.pair()

    _LOGGER.debug("Successfully paired with %s", client.address)
    return True


async def _pair_gen2(
    client: BleakClient,
    phone_id: str,
    vas_vehicle_id: str,
    vehicle_key: str,
    private_key: str,
    device_model: str,
) -> bool:
    """Pair with a Gen 2 R1 or an R2 (see `rivian.pairing`)."""
    secret = get_secret_key(private_key, vehicle_key)
    phone_id_bytes = UUID(phone_id).bytes
    vehicle_id_bytes = UUID(vas_vehicle_id).bytes
    replies: asyncio.Queue[bytes] = asyncio.Queue()
    await client.start_notify(
        GEN2_NOTIFY_UUID, lambda _, data: replies.put_nowait(bytes(data))
    )

    _LOGGER.debug("Sending the phone's hello")
    phone_nonce = secrets.token_bytes(16)
    await client.write_gatt_char(
        GEN2_WRITE_UUID,
        build_phone_auth(secret, phone_id_bytes, phone_nonce),
        response=True,
    )
    try:
        reply = await asyncio.wait_for(replies.get(), GEN2_REPLY_TIMEOUT)
    except TimeoutError:
        _LOGGER.debug(
            "The vehicle didn't answer within %s s. Is it in Set Up for this key?",
            GEN2_REPLY_TIMEOUT,
        )
        return False
    try:
        vehicle_nonce = verify_vehicle_auth(
            reply, secret, vehicle_id_bytes, phone_nonce
        )
    except PairingError as err:
        _LOGGER.debug("Can't pair: %s", err)
        return False

    _LOGGER.debug("Vehicle verified, sending client info")
    await client.write_gatt_char(
        GEN2_WRITE_UUID,
        build_client_info(
            secret, phone_id_bytes, phone_nonce, vehicle_nonce, device_model
        ),
        response=True,
    )

    # The vehicle answers subscribing to the encrypted characteristic with
    # "insufficient authentication", which makes a phone bond. It only accepts
    # "Just Works" bonding in which the phone shares its identity key (IRK).
    _LOGGER.debug("Attempting to pair")
    if platform.system() != "Darwin":
        # macOS bonds on its own when the subscription is refused, and asks the
        # user to confirm; elsewhere bond first
        await client.pair()
    await client.start_notify(GEN2_ENCRYPTED_NOTIFY_UUID, lambda _, __: None)

    _LOGGER.debug("Successfully paired with %s", client.address)
    return True


async def find_phone_key(vas_vehicle_id: str | None = None) -> BLEDevice | None:
    """Find a vehicle in Set Up for a phone key.

    Gen 1 R1s are found by name. Gen 2 R1s and R2s advertise no name, only
    their vehicle service UUID, so they're found only when `vas_vehicle_id` is given.
    """
    service_uuid = vas_vehicle_id and vehicle_service_uuid(vas_vehicle_id)
    return await BleakScanner.find_device_by_filter(
        lambda device, advertisement: (
            advertisement.local_name == DEVICE_LOCAL_NAME
            or service_uuid in advertisement.service_uuids
        )
    )


async def set_bluez_pairable(device: BLEDevice) -> bool:
    """Set bluez to pairable on Linux systems."""
    if (_os := platform.system()) != "Linux":
        raise OSError(f"BlueZ is not available on {_os}-based systems")

    # pylint: disable=import-error, import-outside-toplevel
    from dbus_fast import BusType  # type: ignore
    from dbus_fast.aio import MessageBus  # type: ignore

    try:
        path = device.details["props"]["Adapter"]
    except Exception:  # pylint: disable=broad-except
        path = "/org/bluez/hci0"
        _LOGGER.warning(
            "Couldn't determine BT controller path, defaulting to %s: %s",
            path,
            device.details,
            exc_info=True,
        )

    try:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        introspection = await bus.introspect("org.bluez", path)
        pobject = bus.get_proxy_object("org.bluez", path, introspection)
        iface = pobject.get_interface("org.bluez.Adapter1")
        if not await iface.get_pairable():  # type: ignore[attr-defined]
            await iface.set_pairable(True)  # type: ignore[attr-defined]
        bus.disconnect()
    except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
        _LOGGER.error(ex)
        return False

    return True
