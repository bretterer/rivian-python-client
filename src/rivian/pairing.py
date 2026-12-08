"""Messages of the Gen 2 R1 and R2 phone key Bluetooth handshake (no I/O).

Gen 2 R1s and R2s pair a phone key differently from Gen 1 R1s. Once the vehicle
is in Set Up for the key, the phone:

1. writes a signed hello (`build_phone_auth`) with its phone ID and a nonce
2. checks the vehicle's signed reply (`verify_vehicle_auth`), which carries the
   vehicle's nonce
3. writes its client info (`build_client_info`), signed over both nonces
4. bonds ("Just Works", sharing its identity key), after which the vehicle marks
   the key as paired

Every message is signed with HMAC-SHA256 keyed by the secret `get_secret_key`
derives from the phone's private key and the vehicle's public key, the same one
that signs vehicle commands. Worked out by walthowd in
https://github.com/walthowd/rivian-gen2-key-poc (PROTOCOL.md).
"""

from __future__ import annotations

import hashlib
import hmac
import struct

from google.protobuf.message import DecodeError

from .proto import phone_key_pb2 as pb

HMAC_SHA256 = 1
ID_LENGTH = 16
NONCE_LENGTH = 16

# Transaction IDs go up by 2 and the sequence number by 1, as the Rivian app sends them.
_AUTH_TRANSACTION = 1
_EMPTY_AUTH_TRANSACTION = 3
_CLIENT_INFO_TRANSACTION = 5
_AUTH_SEQ = 1
_CLIENT_INFO_SEQ = 2


class PairingError(ValueError):
    """The vehicle's reply isn't a valid, correctly signed hello."""


def _mac(
    secret: bytes, message_list: bytes, seq: int, sender_id: bytes, *nonces: bytes
) -> bytes:
    data = message_list + struct.pack("<I", seq) + sender_id + b"".join(nonces)
    return hmac.new(secret, data, hashlib.sha256).digest()


def _envelope(
    message_list: pb.MessageList,
    seq: int,
    secret: bytes,
    sender_id: bytes,
    *nonces: bytes,
    excludes_vehicle_nonce: bool = False,
) -> bytes:
    serialized = message_list.SerializeToString()
    envelope = pb.Envelope()
    signed = envelope.signed
    signed.message_list = serialized
    signed.seq = seq
    signed.excludes_vehicle_nonce = excludes_vehicle_nonce
    signed.signature.algorithm = HMAC_SHA256
    signed.signature.mac = _mac(secret, serialized, seq, sender_id, *nonces)
    return envelope.SerializeToString()


def _check_length(name: str, value: bytes, length: int) -> None:
    if len(value) != length:
        raise ValueError(f"{name} must be {length} bytes, not {len(value)}")


def build_phone_auth(secret: bytes, phone_id: bytes, phone_nonce: bytes) -> bytes:
    """Return the phone's hello: its ID and nonce, signed without a vehicle nonce."""
    _check_length("phone_id", phone_id, ID_LENGTH)
    _check_length("phone_nonce", phone_nonce, NONCE_LENGTH)
    message_list = pb.MessageList()
    message = message_list.messages.add(transaction_id=_AUTH_TRANSACTION)
    message.auth.credentials.id = phone_id
    message.auth.credentials.nonce = phone_nonce
    return _envelope(
        message_list,
        _AUTH_SEQ,
        secret,
        phone_id,
        phone_nonce,
        excludes_vehicle_nonce=True,
    )


def verify_vehicle_auth(
    reply: bytes, secret: bytes, vehicle_id: bytes, phone_nonce: bytes
) -> bytes:
    """Check the vehicle's reply to `build_phone_auth` and return its nonce.

    The reply must be signed by this vehicle over both nonces, so a reply from
    another vehicle, for another key, or replayed from an earlier session fails.
    Raises `PairingError` otherwise.
    """
    try:
        signed = pb.Envelope.FromString(reply).signed
        messages = pb.MessageList.FromString(signed.message_list).messages
    except DecodeError as err:
        raise PairingError(f"The vehicle's reply isn't a valid message: {err}") from err
    if not messages or not messages[0].HasField("auth"):
        raise PairingError("The vehicle's reply has no credentials")
    credentials = messages[0].auth.credentials
    if credentials.id and credentials.id != vehicle_id:
        raise PairingError("The reply came from another vehicle")
    if len(credentials.nonce) != NONCE_LENGTH:
        raise PairingError("The vehicle's nonce isn't 16 bytes")
    if signed.excludes_phone_nonce or signed.excludes_vehicle_nonce:
        raise PairingError("The vehicle's signature leaves out a nonce")
    if (
        signed.signature.algorithm != HMAC_SHA256
        or len(signed.signature.mac) != hashlib.sha256().digest_size
    ):
        raise PairingError("The vehicle's reply isn't signed with HMAC-SHA256")
    expected = _mac(
        secret,
        signed.message_list,
        signed.seq,
        vehicle_id,
        phone_nonce,
        credentials.nonce,
    )
    if not hmac.compare_digest(signed.signature.mac, expected):
        raise PairingError(
            "The vehicle's signature doesn't match: the key isn't enrolled for this vehicle"
        )
    return credentials.nonce


def build_client_info(
    secret: bytes,
    phone_id: bytes,
    phone_nonce: bytes,
    vehicle_nonce: bytes,
    device_model: str,
) -> bytes:
    """Return the phone's client info, signed over both nonces.

    Like the Rivian app, this sends an empty credentials message first. A phone
    sends its device model; the vehicle doesn't seem to show or check it.
    """
    _check_length("phone_id", phone_id, ID_LENGTH)
    _check_length("vehicle_nonce", vehicle_nonce, NONCE_LENGTH)
    message_list = pb.MessageList()
    message = message_list.messages.add(transaction_id=_EMPTY_AUTH_TRANSACTION)
    message.auth.credentials.SetInParent()
    message = message_list.messages.add(transaction_id=_CLIENT_INFO_TRANSACTION)
    message.client_info.device.SetInParent()
    message.client_info.device.model = device_model
    return _envelope(
        message_list,
        _CLIENT_INFO_SEQ,
        secret,
        phone_id,
        phone_nonce,
        vehicle_nonce,
    )
