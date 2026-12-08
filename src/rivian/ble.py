"""Rivian BLE handler."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import platform
import secrets
from collections.abc import Awaitable, Coroutine
from functools import partial
from typing import Any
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
POST_BOND_HOLD = 3.0
PAIR_ATTEMPTS = 3
RECONNECT_DELAY = 2.0


class _VehicleRefused(Exception):
    """The vehicle answered, but not as the vehicle for this key."""


# Closing a connection that already dropped can stall through a Bluetooth proxy
DROPPED_DISCONNECT_TIMEOUT = 1.0


class _TryAgain(Exception):
    """Pairing failed in a way that reconnecting can fix."""


class _Unfinished(Exception):
    """Bonded, but pairing didn't finish.

    Not retried: bonding again over the bond already made can fail, so the
    bond needs removing first, which is up to the caller.
    """


DROPPED = "dropped the connection before pairing was done"
DROPPED_ONCE_BONDED = "the connection dropped once bonded"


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
    model. If the vehicle drops the connection before pairing is done, or
    bonding fails, it's reconnected, up to `PAIR_ATTEMPTS` attempts in all.
    It isn't once a Gen 2 R1 or an R2 may have bonded: then it returns False,
    and the bond needs removing before pairing again.
    """
    for attempt in range(1, PAIR_ATTEMPTS + 1):
        try:
            return await _pair_once(
                device,
                phone_id,
                vas_vehicle_id,
                vehicle_key,
                private_key,
                device_model,
            )
        except _VehicleRefused as ex:
            _LOGGER.debug("Can't pair: %s", ex)
            return False
        except _Unfinished as ex:
            _LOGGER.debug(
                "Couldn't finish pairing with %s: %s. It may have left a bond, "
                "so remove the bond before trying again",
                device,
                ex,
            )
            return False
        except _TryAgain as ex:
            if attempt == PAIR_ATTEMPTS:
                _LOGGER.debug(
                    "Couldn't pair with %s: it %s on all %s attempts. Make sure "
                    'you are in the correct vehicle and have selected "Set Up" '
                    "for the appropriate key and try again",
                    device,
                    ex,
                    PAIR_ATTEMPTS,
                )
                return False
            _LOGGER.debug(
                "%s %s, reconnecting in %s s (attempt %s of %s)",
                device,
                ex,
                RECONNECT_DELAY,
                attempt + 1,
                PAIR_ATTEMPTS,
            )
            await asyncio.sleep(RECONNECT_DELAY)
        except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
            _LOGGER.debug(
                "Couldn't connect to %s. "
                'Make sure you are in the correct vehicle and have selected "Set Up" for the appropriate key and try again'
                "%s",
                device,
                ("" if isinstance(ex, asyncio.TimeoutError) else f": {ex}"),
            )
            return False
    return False  # pragma: no cover


async def _pair_once(
    device: BLEDevice,
    phone_id: str,
    vas_vehicle_id: str,
    vehicle_key: str,
    private_key: str,
    device_model: str,
) -> bool:
    """Connect and pair once.

    Raises `_TryAgain` if the connection drops before bonding is done, or a
    Gen 1 R1's bonding fails. Raises `_Unfinished` if a Gen 2 R1 or an R2 may
    have bonded but pairing isn't done.
    """
    dropped = asyncio.Event()
    # set once pairing is done, which for Gen 1 R1s is once bonded
    bonded = asyncio.Event()
    # set once a Gen 2 R1 or an R2 has bonded, before pairing is done
    bond_made = asyncio.Event()

    def disconnected(_: BleakClient) -> None:
        _LOGGER.debug("Disconnected from %s", device)
        dropped.set()

    _LOGGER.debug("Connecting to %s", device)
    client: BleakClient | None = None
    try:
        # Without the services cache: the phone key service is only there while
        # the vehicle is in Set Up, so services from an earlier connection may lack it
        client = await establish_connection(
            BleakClient,
            device,
            device.name or device.address,
            disconnected_callback=disconnected,
            use_services_cache=False,
        )
        # The callback may also have been called for a failed connection
        # attempt before this one; only drops of this connection count
        dropped.clear()
        if not client.is_connected:
            dropped.set()
            raise _TryAgain(DROPPED)
        _LOGGER.debug("Connected to %s", device)
        services = client.services
        if services.get_service(GEN2_PHONE_KEY_SERVICE_UUID):
            handshake = _pair_gen2(
                client,
                phone_id,
                vas_vehicle_id,
                vehicle_key,
                private_key,
                device_model,
                bonded=bonded,
                bond_made=bond_made,
            )
        elif services.get_characteristic(PHONE_ID_VEHICLE_ID_UUID):
            handshake = _pair_gen1(
                client,
                phone_id,
                vas_vehicle_id,
                vehicle_key,
                private_key,
                bonded=bonded,
            )
        else:
            if not client.is_connected:
                # services may be missing because the connection dropped
                raise _TryAgain(DROPPED)
            _LOGGER.debug(
                "%s has no phone key service. It's only there while the vehicle is "
                "in Set Up. On Linux, BlueZ shows no services at all for Gen 2 R1s "
                "and R2s, so pair through an ESPHome Bluetooth proxy instead",
                device,
            )
            return False
        if not await _until_dropped(handshake, client, dropped, bonded, bond_made):
            return False
        # Bonded: a drop from here on doesn't undo it
        if client.is_connected:
            await _hold_after_bond()
        _LOGGER.debug("Successfully paired with %s", client.address)
        return True
    except (_VehicleRefused, _TryAgain, _Unfinished):
        raise
    except Exception:
        if client is not None and not client.is_connected and not bonded.is_set():
            if bond_made.is_set():
                raise _Unfinished(DROPPED_ONCE_BONDED) from None
            raise _TryAgain(DROPPED) from None
        raise
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                if not client.is_connected:
                    async with asyncio.timeout(DROPPED_DISCONNECT_TIMEOUT):
                        await client.disconnect()
                else:
                    await client.disconnect()


async def _until_dropped(
    handshake: Coroutine[Any, Any, bool],
    client: BleakClient,
    dropped: asyncio.Event,
    bonded: asyncio.Event,
    bond_made: asyncio.Event,
) -> bool:
    """Run the handshake, stopping it as soon as the connection drops.

    A dropped connection otherwise goes unnoticed until the step in progress
    times out, which through a Bluetooth proxy can take over 20 seconds.
    Raises `_TryAgain` if the connection drops before bonding is done, or
    `_Unfinished` if it drops once bonded, before pairing is done. A drop once
    pairing is done doesn't undo it.
    """
    task = asyncio.ensure_future(handshake)
    drop = asyncio.ensure_future(dropped.wait())
    link_dropped = False
    try:
        while True:
            await asyncio.wait({task, drop}, return_when=asyncio.FIRST_COMPLETED)
            if client.is_connected:
                # A late disconnect event from an earlier connection attempt:
                # this connection is still up
                dropped.clear()
            # decided here: a late event after this doesn't change it. A link
            # that's down counts even if its event hasn't arrived yet.
            link_dropped = dropped.is_set() or not client.is_connected
            if task.done() or link_dropped:
                break
            drop = asyncio.ensure_future(dropped.wait())
    finally:
        # Being cancelled is passed on by `_cancel`: stop the handshake either way
        try:
            await _cancel(drop)
        finally:
            if not task.done():
                await _cancel(task)
            elif not task.cancelled():
                # read its error, so asyncio doesn't log it as never retrieved
                # when being cancelled skips reading it below
                task.exception()
    # read the handshake's error, so asyncio doesn't log it as never retrieved
    error = None if task.cancelled() else task.exception()
    if link_dropped and bonded.is_set():
        _LOGGER.debug("The connection dropped after bonding, which still counts")
        return True
    if link_dropped and bond_made.is_set():
        if isinstance(error, _Unfinished):
            raise error
        raise _Unfinished(DROPPED_ONCE_BONDED) from error
    if task.cancelled():
        raise _TryAgain(DROPPED)
    if not (paired := task.result()) and link_dropped:
        raise _TryAgain(DROPPED)
    return paired


async def _cancel(task: asyncio.Future[Any]) -> None:
    """Cancel the task and wait for it to end, ignoring how it ends.

    Being cancelled while waiting for it is still passed on. A cancellation
    already under way when called is left to carry on by itself: this only runs
    in cleanup, which it's passing through.
    """
    current = asyncio.current_task()
    cancelling = current.cancelling() if current else 0
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
    # however the task ended, even with a cleanup error, being cancelled while
    # waiting for it is passed on
    if current and current.cancelling() > cancelling:
        raise asyncio.CancelledError


async def _pair_gen1(
    client: BleakClient,
    phone_id: str,
    vas_vehicle_id: str,
    vehicle_key: str,
    private_key: str,
    *,
    bonded: asyncio.Event | None = None,
) -> bool:
    """Pair with a Gen 1 R1. `bonded` is set once bonded."""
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
        raise _VehicleRefused(
            f"incorrect vehicle id: received {vehicle_id_response}, "
            f"expected {vas_vehicle_id}"
        )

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
        await _bond(
            client.start_notify(ACTIVE_ENTRY_CHARACTERISTIC_UUID, lambda _, __: None),
            bonded,
        )
    else:
        await _bond(client.pair(), bonded)
        # Like the Rivian app, subscribe to the protected characteristic over the
        # now encrypted link once bonded. It's optional: the bond is what counts.
        try:
            async with asyncio.timeout(NOTIFICATION_TIMEOUT):
                await client.start_notify(
                    ACTIVE_ENTRY_CHARACTERISTIC_UUID, lambda _, __: None
                )
        except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
            _LOGGER.debug("Couldn't subscribe after pairing: %s", ex)
    return True


async def _bond(bonding: Awaitable[Any], bonded: asyncio.Event | None) -> None:
    """Bond with the vehicle, then set `bonded`.

    Raises `_TryAgain` if it fails.
    """
    try:
        await bonding
    except Exception as ex:
        raise _TryAgain(f"couldn't bond ({ex})") from ex
    if bonded is not None:
        bonded.set()


async def _hold_after_bond() -> None:
    """Stay connected briefly after bonding.

    The Rivian app stays connected to the vehicle as its phone key. Disconnecting
    right after bonding can leave the vehicle without finishing Set Up.
    """
    _LOGGER.debug("Staying connected for %s s", POST_BOND_HOLD)
    await asyncio.sleep(POST_BOND_HOLD)


async def _pair_gen2(
    client: BleakClient,
    phone_id: str,
    vas_vehicle_id: str,
    vehicle_key: str,
    private_key: str,
    device_model: str,
    *,
    bonded: asyncio.Event | None = None,
    bond_made: asyncio.Event | None = None,
) -> bool:
    """Pair with a Gen 2 R1 or an R2 (see `rivian.pairing`).

    `bond_made` is set once bonded, and `bonded` once pairing is done.
    """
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
        raise _VehicleRefused(str(err)) from err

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
    # Pairing is only done once subscribed, so `bonded` is set after that.
    _LOGGER.debug("Attempting to pair")
    subscribe = partial(
        client.start_notify, GEN2_ENCRYPTED_NOTIFY_UUID, lambda _, __: None
    )
    if platform.system() == "Darwin":
        # macOS bonds on its own when the subscription is refused, and asks the
        # user to confirm. It can keep the bond even if the subscription then
        # fails or the connection drops, so from here a retry could be over a bond.
        if bond_made is not None:
            bond_made.set()
        try:
            await subscribe()
        except Exception as ex:
            raise _Unfinished(f"subscribing to bond failed ({ex})") from ex
        if bonded is not None:
            bonded.set()
    else:
        # elsewhere bond first. A failed bond may still have left one, so it
        # counts as possibly bonded from the start.
        if bond_made is not None:
            bond_made.set()
        try:
            await client.pair()
        except Exception as ex:
            raise _Unfinished(f"bonding failed ({ex})") from ex
        try:
            await subscribe()
        except Exception as ex:
            raise _Unfinished(f"subscribing once bonded failed ({ex})") from ex
        if bonded is not None:
            bonded.set()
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
