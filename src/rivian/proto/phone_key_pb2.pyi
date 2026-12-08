from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Envelope(_message.Message):
    __slots__ = ("signed",)
    SIGNED_FIELD_NUMBER: _ClassVar[int]
    signed: Signed
    def __init__(self, signed: _Optional[_Union[Signed, _Mapping]] = ...) -> None: ...

class Signed(_message.Message):
    __slots__ = ("message_list", "seq", "excludes_phone_nonce", "excludes_vehicle_nonce", "signature")
    MESSAGE_LIST_FIELD_NUMBER: _ClassVar[int]
    SEQ_FIELD_NUMBER: _ClassVar[int]
    EXCLUDES_PHONE_NONCE_FIELD_NUMBER: _ClassVar[int]
    EXCLUDES_VEHICLE_NONCE_FIELD_NUMBER: _ClassVar[int]
    SIGNATURE_FIELD_NUMBER: _ClassVar[int]
    message_list: bytes
    seq: int
    excludes_phone_nonce: bool
    excludes_vehicle_nonce: bool
    signature: Signature
    def __init__(self, message_list: _Optional[bytes] = ..., seq: _Optional[int] = ..., excludes_phone_nonce: bool = ..., excludes_vehicle_nonce: bool = ..., signature: _Optional[_Union[Signature, _Mapping]] = ...) -> None: ...

class Signature(_message.Message):
    __slots__ = ("algorithm", "mac")
    ALGORITHM_FIELD_NUMBER: _ClassVar[int]
    MAC_FIELD_NUMBER: _ClassVar[int]
    algorithm: int
    mac: bytes
    def __init__(self, algorithm: _Optional[int] = ..., mac: _Optional[bytes] = ...) -> None: ...

class MessageList(_message.Message):
    __slots__ = ("messages",)
    MESSAGES_FIELD_NUMBER: _ClassVar[int]
    messages: _containers.RepeatedCompositeFieldContainer[Message]
    def __init__(self, messages: _Optional[_Iterable[_Union[Message, _Mapping]]] = ...) -> None: ...

class Message(_message.Message):
    __slots__ = ("transaction_id", "auth", "client_info")
    TRANSACTION_ID_FIELD_NUMBER: _ClassVar[int]
    AUTH_FIELD_NUMBER: _ClassVar[int]
    CLIENT_INFO_FIELD_NUMBER: _ClassVar[int]
    transaction_id: int
    auth: Auth
    client_info: ClientInfo
    def __init__(self, transaction_id: _Optional[int] = ..., auth: _Optional[_Union[Auth, _Mapping]] = ..., client_info: _Optional[_Union[ClientInfo, _Mapping]] = ...) -> None: ...

class Auth(_message.Message):
    __slots__ = ("credentials",)
    CREDENTIALS_FIELD_NUMBER: _ClassVar[int]
    credentials: Credentials
    def __init__(self, credentials: _Optional[_Union[Credentials, _Mapping]] = ...) -> None: ...

class Credentials(_message.Message):
    __slots__ = ("id", "nonce")
    ID_FIELD_NUMBER: _ClassVar[int]
    NONCE_FIELD_NUMBER: _ClassVar[int]
    id: bytes
    nonce: bytes
    def __init__(self, id: _Optional[bytes] = ..., nonce: _Optional[bytes] = ...) -> None: ...

class ClientInfo(_message.Message):
    __slots__ = ("device",)
    DEVICE_FIELD_NUMBER: _ClassVar[int]
    device: Device
    def __init__(self, device: _Optional[_Union[Device, _Mapping]] = ...) -> None: ...

class Device(_message.Message):
    __slots__ = ("model",)
    MODEL_FIELD_NUMBER: _ClassVar[int]
    model: str
    def __init__(self, model: _Optional[str] = ...) -> None: ...
