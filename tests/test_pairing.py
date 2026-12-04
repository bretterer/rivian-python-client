"""Test the Gen 2 R1 and R2 phone key handshake messages."""

from __future__ import annotations

import hashlib
import hmac
import struct

import pytest

from rivian import pairing

SECRET = b"s" * 32
PHONE_ID = b"p" * 16
VEHICLE_ID = b"v" * 16
PHONE_NONCE = b"n" * 16
VEHICLE_NONCE = b"r" * 16


def _mac(secret: bytes, message_list: bytes, seq: int, sender: bytes, *nonces: bytes):
    data = message_list + struct.pack("<I", seq) + sender + b"".join(nonces)
    return hmac.new(secret, data, hashlib.sha256).digest()


def vehicle_reply(
    *,
    vehicle_id: bytes = VEHICLE_ID,
    secret: bytes = SECRET,
    include_id: bool = True,
    excludes: tuple[bool, bool] = (False, False),
    algorithm: int = 1,
    seq: int = 1,
) -> bytes:
    """Spell out a vehicle's reply byte by byte (one-byte lengths), as seen on air."""
    credentials = (b"\x0a\x10" + vehicle_id if include_id else b"") + (
        b"\x12\x10" + VEHICLE_NONCE
    )
    auth = b"\x0a" + bytes([len(credentials)]) + credentials
    message = b"\x2a" + bytes([len(auth)]) + auth
    message_list = b"\x0a" + bytes([len(message)]) + message
    nonces = ([] if excludes[0] else [PHONE_NONCE]) + (
        [] if excludes[1] else [VEHICLE_NONCE]
    )
    mac = _mac(secret, message_list, seq, vehicle_id, *nonces)
    signed = b"\x0a" + bytes([len(message_list)]) + message_list + bytes([0x10, seq])
    signed += (b"\x18\x01" if excludes[0] else b"") + (
        b"\x20\x01" if excludes[1] else b""
    )
    signed += b"\x2a\x24\x08" + bytes([algorithm]) + b"\x12\x20" + mac
    return b"\x12" + bytes([len(signed)]) + signed


def test_build_phone_auth() -> None:
    """The hello matches the Rivian app's layout and size, signed with the phone's nonce."""
    credentials = b"\x0a\x10" + PHONE_ID + b"\x12\x10" + PHONE_NONCE
    message = b"\x08\x01\x2a\x26\x0a\x24" + credentials
    message_list = b"\x0a\x2a" + message
    mac = _mac(SECRET, message_list, 1, PHONE_ID, PHONE_NONCE)
    signed = (
        b"\x0a\x2c" + message_list + b"\x10\x01\x20\x01\x2a\x24\x08\x01\x12\x20" + mac
    )
    expected = b"\x12\x58" + signed

    built = pairing.build_phone_auth(SECRET, PHONE_ID, PHONE_NONCE)
    assert built == expected
    assert len(built) == 90  # the size of the Rivian app's


def test_build_client_info() -> None:
    """Client info matches the Rivian app's layout and size, signed over both nonces."""
    model = b"moto g play - 2024"
    empty_auth = b"\x08\x03\x2a\x02\x0a\x00"
    client_info = b"\x08\x05\x4a\x16\x0a\x14\x12\x12" + model
    message_list = b"\x0a\x06" + empty_auth + b"\x0a\x1a" + client_info
    mac = _mac(SECRET, message_list, 2, PHONE_ID, PHONE_NONCE, VEHICLE_NONCE)
    signed = b"\x0a\x24" + message_list + b"\x10\x02\x2a\x24\x08\x01\x12\x20" + mac
    expected = b"\x12\x4e" + signed

    built = pairing.build_client_info(
        SECRET, PHONE_ID, PHONE_NONCE, VEHICLE_NONCE, model.decode()
    )
    assert built == expected
    assert len(built) == 80  # the size of the Rivian app's, sent from this phone


def test_build_client_info_without_model() -> None:
    """An empty model still sends the device, as an empty message."""
    built = pairing.build_client_info(SECRET, PHONE_ID, PHONE_NONCE, VEHICLE_NONCE, "")
    assert b"\x08\x05\x4a\x02\x0a\x00" in built


@pytest.mark.parametrize(
    ("builder", "args"),
    [
        (pairing.build_phone_auth, (SECRET, b"short", PHONE_NONCE)),
        (pairing.build_phone_auth, (SECRET, PHONE_ID, b"short")),
        (
            pairing.build_client_info,
            (SECRET, PHONE_ID, PHONE_NONCE, b"short", "model"),
        ),
    ],
    ids=["phone-id", "phone-nonce", "vehicle-nonce"],
)
def test_builders_check_lengths(builder, args) -> None:
    """IDs and nonces must be 16 bytes."""
    with pytest.raises(ValueError, match="must be 16 bytes"):
        builder(*args)


def test_verify_vehicle_auth() -> None:
    """A correctly signed reply gives the vehicle's nonce."""
    nonce = pairing.verify_vehicle_auth(
        vehicle_reply(), SECRET, VEHICLE_ID, PHONE_NONCE
    )
    assert nonce == VEHICLE_NONCE


def test_verify_vehicle_auth_without_id() -> None:
    """The vehicle's ID may be left out; the signature still covers it."""
    nonce = pairing.verify_vehicle_auth(
        vehicle_reply(include_id=False), SECRET, VEHICLE_ID, PHONE_NONCE
    )
    assert nonce == VEHICLE_NONCE


@pytest.mark.parametrize(
    ("reply", "match"),
    [
        (vehicle_reply(vehicle_id=b"x" * 16), "another vehicle"),
        (vehicle_reply(secret=b"k" * 32), "doesn't match"),
        (vehicle_reply(excludes=(True, False)), "leaves out a nonce"),
        (vehicle_reply(excludes=(False, True)), "leaves out a nonce"),
        (vehicle_reply(algorithm=2), "HMAC-SHA256"),
        (vehicle_reply()[:40], "isn't a valid message"),
        (b"\x12\x00", "no credentials"),
    ],
    ids=[
        "other-vehicle",
        "wrong-key",
        "no-phone-nonce",
        "no-vehicle-nonce",
        "other-algorithm",
        "truncated",
        "empty",
    ],
)
def test_verify_vehicle_auth_rejects(reply: bytes, match: str) -> None:
    """Replies from another vehicle or key, or missing a nonce, are refused."""
    with pytest.raises(pairing.PairingError, match=match):
        pairing.verify_vehicle_auth(reply, SECRET, VEHICLE_ID, PHONE_NONCE)


def test_verify_vehicle_auth_rejects_a_replay() -> None:
    """A reply signed for another session's phone nonce is refused."""
    with pytest.raises(pairing.PairingError, match="doesn't match"):
        pairing.verify_vehicle_auth(vehicle_reply(), SECRET, VEHICLE_ID, b"o" * 16)
