"""Asynchronous Python client for the Rivian API."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Self

import aiohttp
from aiohttp import ClientResponse, ClientWebSocketResponse

from .const import (
    VEHICLE_STATE_PROPERTIES,
    VEHICLE_STATES_SUBSCRIPTION_ONLY_PROPERTIES,
    VEHICLE_STATES_SUBSCRIPTION_PROPERTIES,
    VehicleCommand,
)
from .exceptions import (
    RivianApiException,
    RivianApiRateLimitError,
    RivianBadRequestError,
    RivianClientRejectedError,
    RivianDataError,
    RivianInvalidCredentials,
    RivianInvalidOTP,
    RivianPhoneLimitReachedError,
    RivianSchemaError,
    RivianTemporarilyLockedError,
    RivianUnauthenticated,
)
from .parallax import (
    CLIMATE_HOLD_SETTING_RVM,
    CLIMATE_HOLD_STATUS_RVM,
    GEAR_GUARD_CAMERAS,
    START_LIVE_STREAMING_RVM,
    UPDATED_TRIP_MODEL,
    encode_climate_hold_setting,
    encode_command,
    encode_end_trip,
    encode_live_streaming,
    encode_vehicle_operation,
)
from .parallax.vehicle_command import (
    HVAC_LEVEL_COMMANDS,
    check_charge_limit,
    check_hvac_level,
    check_temperature,
)
from .utils import generate_vehicle_command_hmac, send_deprecation_warning
from .ws_monitor import WebSocketMonitor

_LOGGER = logging.getLogger(__name__)

GRAPHQL_BASEPATH = "https://rivian.com/api/gql"
GRAPHQL_GATEWAY = GRAPHQL_BASEPATH + "/gateway/graphql"
GRAPHQL_ORDERS = GRAPHQL_BASEPATH + "/orders/graphql"
GRAPHQL_WEBSOCKET = "wss://api.rivian.com/gql-consumer-subscriptions/graphql"

APOLLO_CLIENT_NAME = "com.rivian.ios.consumer-apollo-ios"

BASE_HEADERS = {
    "User-Agent": "RivianApp/707 CFNetwork/1237 Darwin/20.4.0",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Apollographql-Client-Name": APOLLO_CLIENT_NAME,
}

CLOUD_CONNECTION_TEMPLATE = "{ lastSync isOnline }"
LOCATION_TEMPLATE = "{ latitude longitude timeStamp isAuthorized }"
# `isAuthorized` is only available when subscribing
QUERY_LOCATION_TEMPLATE = "{ latitude longitude timeStamp }"
LOCATION_ERROR_TEMPLATE = (
    "{ timeStamp positionVertical positionHorizontal speed bearing }"
)
VALUE_TEMPLATE = "{ timeStamp value }"
TEMPLATE_MAP = {
    "cloudConnection": CLOUD_CONNECTION_TEMPLATE,
    "gnssLocation": LOCATION_TEMPLATE,
    "gnssError": LOCATION_ERROR_TEMPLATE,
}
QUERY_TEMPLATE_MAP = TEMPLATE_MAP | {"gnssLocation": QUERY_LOCATION_TEMPLATE}

# Charging network ids the Rivian app sends with a trip. The vehicle plans its own
# charging stops, and these were a soft preference with no visible effect, so all
# are always sent. `plan_trip` takes them to plan the same trip.
CHARGING_NETWORK_IDS = (
    "10001",  # Rivian Adventure
    "10002",  # Rivian Waypoints
    "10025",  # ChargePoint
    "10027",  # Electrify America
    "10030",  # EV Connect
    "10031",  # EVgo
    "10032",  # FLO
    "10033",  # FLO
    "10045",  # Shell Recharge
    "10050",  # Tesla
    "10056",  # IONNA
)

# Minutes; the durations the Rivian app offers
CLIMATE_HOLD_DURATIONS = range(120, 481, 15)

ERROR_CODE_CLASS_MAP: dict[str, type[RivianApiException]] = {
    "BAD_CURRENT_PASSWORD": RivianInvalidCredentials,
    "BAD_REQUEST_ERROR": RivianBadRequestError,
    "DATA_ERROR": RivianDataError,
    # The query names an operation or field the server doesn't have
    "GRAPHQL_VALIDATION_FAILED": RivianSchemaError,
    "INTERNAL_SERVER_ERROR": RivianApiException,
    "RATE_LIMIT": RivianApiRateLimitError,
    "SESSION_MANAGER_ERROR": RivianTemporarilyLockedError,
    "UNAUTHENTICATED": RivianUnauthenticated,
}


def _iso_date(value: date | str) -> str:
    """Format a date (or the date of a datetime) as YYYY-MM-DD; pass strings through."""
    return value if isinstance(value, str) else value.strftime("%Y-%m-%d")


def _command_id(command_id: str | None = None) -> str:
    """Return a Parallax command id as a canonical UUID string, or a new one."""
    if command_id is None:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(str(command_id)))
    except ValueError as err:
        raise RivianBadRequestError("A command id must be a UUID") from err


_MFA_CHANNEL_FIELDS = (
    "{ __typename "
    "... on MfaEmailChannel { mfaId default email } "
    "... on MfaPhoneChannel { mfaId default phone } "
    "... on MfaAuthenticatorChannel { mfaId nickname authenticatorType default } }"
)
# Only the session token is asked for: the newer Rivian apps no longer ask for
# accessToken or refreshToken, and nothing here used them
LOGIN_MUTATION = (
    "mutation Login($email: String!, $password: String!) { "
    "login(email: $email, password: $password) { __typename "
    "... on MobileLoginResponse { userSessionToken } "
    "... on MobileMFALoginResponse { otpToken "
    f"targetChannel {_MFA_CHANNEL_FIELDS} channels {_MFA_CHANNEL_FIELDS} }} }} }}"
)
# Tried in order; the newer Rivian apps use loginWithOTPV2
OTP_LOGIN_FIELDS = ("loginWithOTP", "loginWithOTPV2")
OTP_LOGIN_MUTATION = (
    "mutation LoginWithOTP($email: String!, $otpCode: String!, $otpToken: String!) { "
    "{field}(email: $email, otpCode: $otpCode, otpToken: $otpToken) { __typename "
    "... on MobileLoginResponse { userSessionToken } } }"
)
RESEND_OTP_MUTATION = (
    "mutation ResendOTPCode($otpToken: String!, $mfaId: String) { "
    "resendOTPCode(otpToken: $otpToken, mfaId: $mfaId) { success otpToken } }"
)
_MFA_CHANNEL_TYPES = {
    "MfaEmailChannel": "email",
    "MfaPhoneChannel": "phone",
    "MfaAuthenticatorChannel": "authenticator",
}


@dataclass(frozen=True)
class MfaChannel:
    """Somewhere Rivian can send a one-time login code."""

    mfa_id: str
    # email, phone or authenticator
    type: str
    default: bool
    # The (masked) email address or phone number, or an authenticator's nickname
    destination: str | None

    @classmethod
    def from_data(cls, data: dict[str, Any] | None) -> MfaChannel | None:
        """Make a channel from a login response's, or None if it isn't one."""
        if not data or not (mfa_id := data.get("mfaId")):
            return None
        return cls(
            mfa_id=mfa_id,
            type=_MFA_CHANNEL_TYPES.get(data.get("__typename", ""), "unknown"),
            default=bool(data.get("default")),
            destination=data.get("email") or data.get("phone") or data.get("nickname"),
        )


class Rivian:
    """Main class for the Rivian API Client"""

    def __init__(
        self,
        request_timeout: int = 10,
        session: aiohttp.client.ClientSession | None = None,
        *,
        access_token: str = "",
        refresh_token: str = "",
        csrf_token: str = "",
        app_session_token: str = "",
        user_session_token: str = "",
    ) -> None:
        self._session = session
        self._close_session = False

        self._access_token = access_token
        self._refresh_token = refresh_token
        self._csrf_token = csrf_token
        self._app_session_token = app_session_token
        self._user_session_token = user_session_token

        self.request_timeout = request_timeout

        self._otp_needed = False
        self._otp_token = ""
        self._otp_channels: list[MfaChannel] = []
        self._otp_target_channel: MfaChannel | None = None

        # Held while connecting, so subscribes started together, or while a closing
        # connection is replaced, share one connection
        self._ws_connect_lock = asyncio.Lock()
        self._ws_monitor: WebSocketMonitor | None = None
        self._subscriptions: dict[str, str] = {}
        # Subscriptions still being started, which need the connection kept open
        self._starting_subscriptions = 0

    @property
    def ws_backoff_remaining(self) -> float:
        """Seconds until the web socket may reconnect after a failed connection.

        0 when it isn't backing off. While it is, subscribe_for_* fail without
        connecting.
        """
        return self._ws_monitor.backoff_remaining if self._ws_monitor else 0

    @property
    def ws_rate_limited(self) -> bool:
        """Whether the web socket is backing off after a rate limit.

        True for the rest of the backoff, including on a new client for the same
        session; False when backing off for a missing acknowledgement instead.
        """
        return self._ws_monitor.rate_limited if self._ws_monitor else False

    @property
    def ws_unauthenticated(self) -> bool:
        """Whether the server closed the latest web socket as unauthenticated.

        The session needs a new login; the web socket doesn't reconnect.
        """
        return self._ws_monitor.unauthenticated if self._ws_monitor else False

    @property
    def otp_needed(self) -> bool:
        """Whether the last `authenticate` needs a one-time code to finish."""
        return self._otp_needed

    @property
    def otp_channels(self) -> list[MfaChannel]:
        """Where Rivian can send the one-time code, after `authenticate` asks for one."""
        return list(self._otp_channels)

    @property
    def otp_target_channel(self) -> MfaChannel | None:
        """Where Rivian sent the one-time code, if it said."""
        return self._otp_target_channel

    @property
    def user_session_token(self) -> str:
        """The signed-in session's token, once `authenticate` or `validate_otp` succeeds."""
        return self._user_session_token

    def _headers(
        self, *, csrf: bool = True, user_session: bool = True
    ) -> dict[str, str]:
        """Headers for a gateway request, leaving out any token this client lacks.

        The CSRF token and app session are only sent when this client has them, so
        requests still go out if Rivian stops issuing them.
        """
        headers = dict(BASE_HEADERS)
        if csrf and self._csrf_token:
            headers["Csrf-Token"] = self._csrf_token
        if self._app_session_token:
            headers["A-Sess"] = self._app_session_token
        if user_session and self._user_session_token:
            headers["U-Sess"] = self._user_session_token
        return headers

    async def create_csrf_token(self) -> None:
        """Create cross-site-request-forgery (csrf) token.

        If Rivian no longer has the operation, carries on without one: the newer
        Rivian apps sign in with only a user session.
        """
        url = GRAPHQL_GATEWAY

        headers = {**BASE_HEADERS}

        graphql_json = {
            "operationName": "CreateCSRFToken",
            "query": "mutation CreateCSRFToken {\n  createCsrfToken {\n    __typename\n    csrfToken\n    appSessionToken\n  }\n}",
            "variables": None,
        }

        try:
            response = await self.__graphql_query(headers, url, graphql_json)
        except RivianSchemaError:
            _LOGGER.info("Rivian no longer issues CSRF tokens; continuing without one")
            self._csrf_token = ""
            self._app_session_token = ""
            return

        response_json = await response.json()

        csrf_data = (response_json.get("data") or {}).get("createCsrfToken") or {}
        self._csrf_token = csrf_data.get("csrfToken") or ""
        self._app_session_token = csrf_data.get("appSessionToken") or ""

    def _set_user_session(self, login_data: dict[str, Any] | None) -> None:
        """Keep the session token from a successful login response."""
        if not (token := (login_data or {}).get("userSessionToken")):
            raise RivianApiException(
                "Rivian's login response didn't include a user session", login_data
            )
        self._user_session_token = token
        self._otp_needed = False
        self._otp_token = ""
        self._otp_channels = []
        self._otp_target_channel = None

    async def authenticate(self, username: str, password: str) -> None:
        """Authenticate against the Rivian GraphQL API with Username and Password.

        When the account uses two-factor authentication, `otp_needed` is then True,
        `otp_channels` says where a code can be sent, and `validate_otp` finishes.
        """
        url = GRAPHQL_GATEWAY

        headers = self._headers(user_session=False)

        graphql_json = {
            "operationName": "Login",
            "query": LOGIN_MUTATION,
            "variables": {"email": username, "password": password},
        }

        response = await self.__graphql_query(headers, url, graphql_json)

        response_json = await response.json()

        login_data = (response_json.get("data") or {}).get("login") or {}

        if "otpToken" in login_data:
            self._otp_needed = True
            self._otp_token = login_data["otpToken"]
            self._otp_channels = [
                channel
                for data in login_data.get("channels") or []
                if (channel := MfaChannel.from_data(data))
            ]
            self._otp_target_channel = MfaChannel.from_data(
                login_data.get("targetChannel")
            )
        else:
            self._set_user_session(login_data)

    async def authenticate_graphql(
        self, username: str, password: str
    ) -> None:  # pragma: no cover
        """### DEPRECATED (use `authenticate` instead)

        Authenticate against the Rivian GraphQL API with Username and Password.
        """
        send_deprecation_warning("authenticate_graphql", "authenticate")
        return await self.authenticate(username=username, password=password)

    async def validate_otp(self, username: str, otp_code: str) -> None:
        """Validates OTP against the Rivian GraphQL API with Username, OTP Code, and OTP Token.

        Uses `loginWithOTP`, and `loginWithOTPV2` (the newer Rivian apps') if Rivian
        no longer has the first. Either is only tried once the server has refused
        the query outright, so a code is never used twice.
        """
        url = GRAPHQL_GATEWAY

        for field in OTP_LOGIN_FIELDS:
            graphql_json = {
                "operationName": "LoginWithOTP",
                "query": OTP_LOGIN_MUTATION.replace("{field}", field),
                "variables": {
                    "email": username,
                    "otpCode": otp_code,
                    "otpToken": self._otp_token,
                },
            }
            try:
                response = await self.__graphql_query(
                    self._headers(user_session=False), url, graphql_json
                )
            except RivianSchemaError:
                if field == OTP_LOGIN_FIELDS[-1]:
                    raise
                _LOGGER.debug("Rivian has no %s; trying the next login", field)
                continue
            break

        response_json = await response.json()

        self._set_user_session((response_json.get("data") or {}).get(field))

    async def resend_otp(self, mfa_id: str | None = None) -> None:
        """Send the one-time code again, to the channel with `mfa_id` if given.

        `mfa_id` is from `otp_channels`; without one, Rivian picks the channel.
        """
        if not (otp_token := self._otp_token):
            raise RivianBadRequestError("No login is waiting for a one-time code")

        graphql_json = {
            "operationName": "ResendOTPCode",
            "query": RESEND_OTP_MUTATION,
            "variables": {"otpToken": otp_token, "mfaId": mfa_id},
        }

        response = await self.__graphql_query(
            self._headers(user_session=False), GRAPHQL_GATEWAY, graphql_json
        )

        response_json = await response.json()

        if self._otp_token != otp_token:
            # A newer login started meanwhile; its code challenge replaces this one
            _LOGGER.debug("Ignoring a resent code for an older login")
            return

        data = (response_json.get("data") or {}).get("resendOTPCode") or {}
        if not data.get("success"):
            raise RivianApiException("Rivian didn't send a new code", response_json)
        if new_token := data.get("otpToken"):
            self._otp_token = new_token
        if mfa_id:
            self._otp_target_channel = next(
                (c for c in self._otp_channels if c.mfa_id == mfa_id),
                self._otp_target_channel,
            )

    async def validate_otp_graphql(
        self, username: str, otpCode: str
    ) -> None:  # pragma: no cover
        """### DEPRECATED (use `validate_otp` instead)

        Validates OTP against the Rivian GraphQL API with Username, OTP Code, and OTP Token.
        """
        send_deprecation_warning("validate_otp_graphql", "validate_otp")
        return await self.validate_otp(username=username, otp_code=otpCode)

    async def disenroll_phone(self, identity_id: str) -> bool:
        """Disenroll a phone."""
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "DisenrollPhone",
            "variables": {"attrs": {"enrollmentId": identity_id}},
            "query": "mutation DisenrollPhone($attrs: DisenrollPhoneAttributes!) { disenrollPhone(attrs: $attrs) { __typename success } }",
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            return data.get("data", {}).get("disenrollPhone", {}).get("success")
        return False

    async def enroll_phone(
        self,
        user_id: str,
        vehicle_id: str,
        device_type: str,
        device_name: str,
        public_key: str,
    ) -> bool:
        """Enroll a phone.

        To generate a public/private key for enrollment, use the `utils.generate_key_pair` function.
        The private key will need to be retained to sign commands sent via the `send_vehicle_command` method.
        To enable vehicle control, the phone will then also need to be paired locally via BLE,
        which can be done via `ble.pair_phone`.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "EnrollPhone",
            "variables": {
                "attrs": {
                    "userId": user_id,
                    "vehicleId": vehicle_id,
                    "publicKey": public_key,
                    "type": device_type,
                    "name": device_name,
                }
            },
            "query": "mutation EnrollPhone($attrs: EnrollPhoneAttributes!) { enrollPhone(attrs: $attrs) { __typename success } }",
        }
        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            if data.get("data", {}).get("enrollPhone", {}).get("success"):
                return True
        return False

    async def get_drivers_and_keys(self, vehicle_id: str) -> ClientResponse:
        """Get drivers and keys."""
        url = GRAPHQL_GATEWAY
        headers = self._headers(csrf=False)

        graphql_json = {
            "operationName": "DriversAndKeys",
            "query": "query DriversAndKeys($vehicleId:String){getVehicle(id:$vehicleId){__typename id vin invitedUsers{__typename...on ProvisionedUser{firstName lastName email roles userId devices{type mappedIdentityId id hrid deviceName isPaired isEnabled}}...on UnprovisionedUser{email inviteId status}}}}",
            "variables": {"vehicleId": vehicle_id},
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_user_information(
        self, include_phones: bool = False, include_configuration: bool = False
    ) -> ClientResponse:
        """Get user information.

        With `include_configuration`, each vehicle also has its
        `mobileConfiguration`: the trim, drive system and exterior and interior
        color options (`optionId`, `optionName`).
        """
        url = GRAPHQL_GATEWAY

        headers = self._headers(csrf=False)

        option = "{ optionId optionName }"
        configuration_fragment = (
            f"mobileConfiguration {{ trimOption {option} driveSystemOption {option} "
            f"exteriorColorOption {option} interiorColorOption {option} }}"
            if include_configuration
            else ""
        )
        vehicles_fragment = f"vehicles {{ id vin name vas {{ __typename vasVehicleId vehiclePublicKey }} roles state createdAt updatedAt vehicle {{ __typename id vin modelYear make model expectedBuildDate plannedBuildDate expectedGeneralAssemblyStartDate actualGeneralAssemblyDate {configuration_fragment} vehicleState {{ supportedFeatures {{ __typename name status }} }} }} }}"
        phones_fragment = "enrolledPhones { __typename vas { __typename vasPhoneId publicKey } enrolled { __typename deviceType deviceName vehicleId identityId shortName } }"
        _2fa_fragment = "registrationChannels { type }"

        graphql_json = {
            "operationName": "getUserInfo",
            "query": f"query getUserInfo {{ currentUser {{ __typename id {vehicles_fragment} {_2fa_fragment} {phones_fragment if include_phones else ''} }} }}",
            "variables": None,
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_vehicle_orders(self) -> ClientResponse:
        """Get the account's vehicle orders (pre-orders and vehicles).

        Only each order's `id` is requested; pass it to `get_vehicle_order`.
        """
        url = GRAPHQL_GATEWAY

        headers = self._headers()

        graphql_json = {
            "operationName": "vehicleOrders",
            "query": "query vehicleOrders { orders(input: { orderTypes: [PRE_ORDER, VEHICLE] pageInfo: { from: 0 size: 100 } }) { data { id } } }",
            "variables": None,
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_vehicle_order(self, order_id: str) -> ClientResponse:
        """Get a vehicle order's vehicle and configuration.

        `vehicleId` (the account vehicle's `vehicle.id`) links an order to its
        vehicle; `vin` can be null even for a delivered vehicle's order.

        Only the configuration is requested (the ruleset's vehicle, version and
        country, and each option's `optionId`, `optionName` and whether it shows
        on the exterior or interior), not the order's addresses or payments.
        """
        url = GRAPHQL_ORDERS

        headers = self._headers()

        graphql_json = {
            "operationName": "order",
            "query": "query order($id: String!) { order(id: $id) { id vehicleId vin items { configuration { ruleset { meta { vehicle version country } } options { optionId optionName optionDetails { visualExterior visualInterior } } } } } }",
            "variables": {"id": order_id},
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_registered_wallboxes(self) -> ClientResponse:
        """Get registered wallboxes."""
        url = GRAPHQL_GATEWAY

        headers = self._headers()

        graphql_json = {
            "operationName": "getRegisteredWallboxes",
            "query": "query getRegisteredWallboxes {\n  getRegisteredWallboxes {\n    __typename\n    wallboxId\n    userId\n    wifiId\n    name\n    linked\n    latitude\n    longitude\n    chargingStatus\n    power\n    currentVoltage\n    currentAmps\n    softwareVersion\n    model\n    serialNumber\n    maxAmps\n    maxVoltage\n    maxPower\n  }\n}",
            "variables": None,
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_vehicle_command_state(self, command_id: str) -> ClientResponse:
        """Get vehicle command state."""
        url = GRAPHQL_GATEWAY

        headers = self._headers(csrf=False)

        graphql_query = "query getVehicleCommand($id: String!) { getVehicleCommand(id: $id) { __typename id command createdAt state responseCode statusCode } }"

        graphql_json = {
            "operationName": "getVehicleCommand",
            "query": graphql_query,
            "variables": {"id": command_id},
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_vehicle_images(
        self,
        *,
        extension: str | None = None,
        resolution: str | None = None,
        vehicle_version: str | None = None,
        preorder_version: str | None = None,
    ) -> ClientResponse:
        """Get vehicle images.

        Known parameter values:
          - extension: `png`, `webp`
          - resolution: `@1x`, `@2x`, `@3x` (for png); `hdpi`, `xhdpi`, `xxhdpi`, `xxxhdpi` (for webp)
          - vehicle_version/preorder_version: `1`, `2` (all other values return v1 images)
        """
        url = GRAPHQL_GATEWAY

        headers = self._headers(csrf=False)

        graphql_query = "query getVehicleImages( $extension: String $resolution: String $versionForVehicle: String $versionForPreOrder: String ) { getVehicleOrderMobileImages( resolution: $resolution extension: $extension version: $versionForPreOrder ) { ...image } getVehicleMobileImages( resolution: $resolution extension: $extension version: $versionForVehicle ) { ...image } } fragment image on VehicleMobileImage { orderId vehicleId url extension resolution size design placement overlays { url overlay zIndex } }"

        graphql_json = {
            "operationName": "getVehicleImages",
            "query": graphql_query,
            "variables": {
                "extension": extension,
                "resolution": resolution,
                "versionForVehicle": vehicle_version,
                "versionForPreOrder": preorder_version,
            },
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_vehicle_state(
        self, vin: str, properties: set[str] | None = None
    ) -> ClientResponse:
        """Get vehicle state."""
        if not properties:
            properties = VEHICLE_STATE_PROPERTIES
        elif (
            subscription_properties
            := VEHICLE_STATES_SUBSCRIPTION_ONLY_PROPERTIES.intersection(properties)
        ):
            _LOGGER.warning(
                "Subscription only properties have been identified and removed: %s",
                ", ".join(subscription_properties),
            )
            properties.difference_update(subscription_properties)

        url = GRAPHQL_GATEWAY

        headers = self._headers(csrf=False)

        graphql_query = "query GetVehicleState($vehicleID: String!) {\n  vehicleState(id: $vehicleID) "
        graphql_query += self._build_vehicle_state_fragment(
            properties, QUERY_TEMPLATE_MAP
        )
        graphql_query += "}"

        graphql_json = {
            "operationName": "GetVehicleState",
            "query": graphql_query,
            "variables": {"vehicleID": vin},
        }

        return await self.__graphql_query(headers, url, graphql_json)

    async def get_charging_schedules(self, vehicle_id: str) -> ClientResponse:
        """Get charging schedules for a vehicle."""
        url = GRAPHQL_GATEWAY
        headers = self._headers(csrf=False)
        graphql_json = {
            "operationName": "getVehicleChargingSchedules",
            "query": "query getVehicleChargingSchedules($vehicleId: String!) {\n  getVehicle(id: $vehicleId) {\n    chargingSchedules {\n      weekDays\n      startTime\n      duration\n      location {\n        latitude\n        longitude\n      }\n      amperage\n      enabled\n    }\n  }\n}",
            "variables": {"vehicleId": vehicle_id},
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def set_charging_schedules(
        self, vehicle_id: str, schedules: list[dict[str, Any]]
    ) -> ClientResponse:
        """Set charging schedules for a vehicle."""
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "setChargingSchedules",
            "query": "mutation setChargingSchedules($vehicleId: String!, $chargingSchedules: [InputChargingSchedule!]!) {\n  setChargingSchedules(vehicleId: $vehicleId, chargingSchedules: $chargingSchedules) {\n    __typename\n    success\n  }\n}",
            "variables": {
                "vehicleId": vehicle_id,
                "chargingSchedules": schedules,
            },
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def create_departure_schedule(
        self, vehicle_id: str, schedule: dict[str, Any]
    ) -> ClientResponse:
        """Create a departure schedule for a vehicle.

        The vehicle preconditions the cabin ahead of each departure, which also works
        for vehicles without an enrolled phone. A schedule that departs within the next
        few minutes starts preconditioning right away, and it runs until the departure time.

        Example schedule:
            {
                "name": "Weekdays",
                "isEnabled": True,
                "repeatsWeekly": {"days": ["Monday"], "startsAtMin": 450, "skippedOn": []},
                "departureSettings": {
                    "shouldOverrideChargeSchedule": False,
                    "comfortSettings": {
                        "cabinTempCelsius": 21,
                        "frontDefogDefrost": "Off",
                        "surfaceHeatVentLevels": {
                            "frontLeftSeat": "Off",
                            "frontRightSeat": "Off",
                            "rearLeftSeat": "Off",
                            "rearRightSeat": "Off",
                            "steeringWheel": "Off",
                        },
                    },
                },
            }

        `startsAtMin` is the departure time in minutes after midnight, local to the vehicle.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "CreateDepartureSchedule",
            "query": "mutation CreateDepartureSchedule($vehicleId: String!, $schedule: InputDepartureSchedule!) { createDepartureSchedule(vehicleId: $vehicleId, schedule: $schedule) { __typename success } }",
            "variables": {"vehicleId": vehicle_id, "schedule": schedule},
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def update_departure_schedule(
        self, vehicle_id: str, schedule_id: str, schedule: dict[str, Any]
    ) -> ClientResponse:
        """Update a departure schedule for a vehicle.

        See `create_departure_schedule` for the format of `schedule`.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "UpdateDepartureSchedule",
            "query": "mutation UpdateDepartureSchedule($vehicleId: String!, $scheduleId: String!, $schedule: InputDepartureSchedule!) { updateDepartureSchedule(vehicleId: $vehicleId, scheduleId: $scheduleId, schedule: $schedule) { __typename success } }",
            "variables": {
                "vehicleId": vehicle_id,
                "scheduleId": schedule_id,
                "schedule": schedule,
            },
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def delete_departure_schedule(
        self, vehicle_id: str, schedule_id: str
    ) -> ClientResponse:
        """Delete a departure schedule for a vehicle.

        This also stops preconditioning that the schedule has already started.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "DeleteDepartureSchedule",
            "query": "mutation DeleteDepartureSchedule($vehicleId: String!, $scheduleId: String!) { deleteDepartureSchedule(vehicleId: $vehicleId, scheduleId: $scheduleId) { __typename success } }",
            "variables": {"vehicleId": vehicle_id, "scheduleId": schedule_id},
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def skip_next_scheduled_departure(
        self, vehicle_id: str, schedule_id: str, skip_date: date | str
    ) -> ClientResponse:
        """Skip a departure schedule's departure on `skip_date`.

        `skip_date` is a date, or an ISO date string such as "2026-10-14", local to
        the vehicle. It is added to the schedule's `skippedOn` list.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "SkipNextScheduledDeparture",
            "query": "mutation SkipNextScheduledDeparture($vehicleId: String!, $scheduleId: String!, $skipDate: String!) { skipNextScheduledDeparture(vehicleId: $vehicleId, scheduleId: $scheduleId, skipDate: $skipDate) { __typename success } }",
            "variables": {
                "vehicleId": vehicle_id,
                "scheduleId": schedule_id,
                "skipDate": _iso_date(skip_date),
            },
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def depart_now(
        self, vehicle_id: str, schedule_id: str, skip_date: date | str
    ) -> ClientResponse:
        """Depart now instead of at the departure schedule's time on `skip_date`.

        `skip_date` is a date, or an ISO date string such as "2026-10-14", local to
        the vehicle. Like `skip_next_scheduled_departure`, it adds the date to the
        schedule's `skippedOn` list. It does not stop preconditioning that has already
        started, which keeps running until the departure time.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "DepartNow",
            "query": "mutation DepartNow($vehicleId: String!, $scheduleId: String!, $skipDate: String!) { departNow(vehicleId: $vehicleId, scheduleId: $scheduleId, skipDate: $skipDate) { __typename success } }",
            "variables": {
                "vehicleId": vehicle_id,
                "scheduleId": schedule_id,
                "skipDate": _iso_date(skip_date),
            },
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def search_places(
        self, query: str, latitude: float, longitude: float
    ) -> list[dict[str, Any]]:
        """Search for places like the Rivian app's map search.

        Results come in the search's own order, each with a Google place `id`,
        `name`, `location` and the `driveDetails` from `latitude`, `longitude`.
        Raises `RivianApiException` if the search fails, so an empty list means
        nothing was found.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "places",
            "query": "query places($params: PlacesQueryParams!) { places(params: $params) { results { id name location { formattedAddress coordinate { latitude longitude } navCoordinate { latitude longitude } } driveDetails { driveDistance driveDuration } } } }",
            "variables": {
                "params": {
                    "query": query,
                    "userLocation": {"latitude": latitude, "longitude": longitude},
                    "autocomplete": "None",
                }
            },
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        data = await self.__places_data(response)
        return data.get("results") or []

    async def suggest_places(
        self, query: str, latitude: float, longitude: float
    ) -> list[str]:
        """Suggest search texts for partial text, for type-ahead in a place search.

        Raises `RivianApiException` if the request fails.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "places",
            "query": "query places($params: PlacesQueryParams!) { places(params: $params) { queryPredictions { query } } }",
            "variables": {
                "params": {
                    "query": query,
                    "userLocation": {"latitude": latitude, "longitude": longitude},
                    "autocomplete": "Place",
                }
            },
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        data = await self.__places_data(response)
        return [p["query"] for p in data.get("queryPredictions") or []]

    @staticmethod
    async def __places_data(response: ClientResponse) -> dict[str, Any]:
        """Return a places query's `places` data, raising if the request failed."""
        data = await response.json()
        if response.status != 200:
            raise RivianApiException(
                "Error occurred while searching for places.", response.status, data
            )
        return (data.get("data") or {}).get("places") or {}

    async def send_location_to_vehicle(
        self, vehicle_id: str, location: str
    ) -> ClientResponse:
        """Send a destination to a vehicle's navigation, waking it if needed.

        `location` is an address, a place, coordinates as "lat,lng", or a map link,
        and Rivian parses it. A `publishResponse.result` of 0 means the request was
        accepted.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "parseAndShareLocationToVehicle",
            "query": "mutation parseAndShareLocationToVehicle($str: String!, $vehicleId: String!, $requiresWakeup: Boolean) { parseAndShareLocationToVehicle(str: $str, vehicleId: $vehicleId, requiresWakeup: $requiresWakeup) { __typename publishResponse { __typename result } } }",
            "variables": {
                "str": location,
                "vehicleId": vehicle_id,
                "requiresWakeup": True,
            },
        }
        return await self.__graphql_query(headers, url, graphql_json)

    async def plan_trip(
        self,
        vehicle_id: str,
        origin: tuple[float, float],
        stops: list[tuple[float, float]],
        min_arrival_soc: int = 20,
        starting_soc: float | None = None,
        *,
        starting_range_meters: float | None = None,
        min_charger_arrival_soc: float | None = None,
        drive_mode: str | None = None,
        trailer_profile: str | None = None,
        has_adapter: bool | None = None,
        network_preferences: dict[str, int] | None = None,
        avoid_tolls: bool | None = None,
        avoid_ferries: bool | None = None,
        avoid_highways: bool | None = None,
        departure_time: datetime | None = None,
    ) -> dict[str, Any]:
        """Plan a trip with Rivian's trip planner, without sending it to a vehicle.

        `origin` and `stops` are (latitude, longitude), in order. The planner adds
        charging stops to arrive with at least `min_arrival_soc` percent, leaving
        with `starting_soc` percent, or a full battery without one.

        The rest are the planner's other inputs. Each is left out of the request
        when it isn't given, and the planner then uses its own default:

        - `starting_range_meters`: the range to leave with. In testing it didn't
          change a plan.
        - `min_charger_arrival_soc`: the planner's `chargerArrivalSocPercent`, the
          least charge, in percent, to reach each charging stop with. In testing 10
          planned the same as leaving it out, and 0 let a stop be reached nearly
          empty.
        - `drive_mode`: "EVERYDAY", "DISTANCE", "SPORT", "WINTER", "OFF_ROAD_AUTO",
          "OFF_ROAD_SAND", "OFF_ROAD_ROCKS", "OFF_ROAD_SPORT_AUTO" or
          "OFF_ROAD_SPORT_DRIFT".
        - `trailer_profile`: "DEFAULT", "TRAILER_1", "TRAILER_2", "TRAILER_3" or
          "NONE".
        - `has_adapter`: False keeps to chargers that need no adapter.
        - `network_preferences`: a whole number for each charging network id. The
          app sends 1 for each network the driver chose, as in `{"10001": 1}`. In
          testing a network at 0 was still used.
        - `avoid_tolls`, `avoid_ferries`, `avoid_highways`: giving any one sends all
          three, the others as False, as the planner refuses fewer.
        - `departure_time`: when to leave, with a time zone. It moves the arrival
          and departure times of the waypoints, not the drive time.

        To plan the trip `send_trip_to_vehicle` sends, as the app does, give
        `has_adapter` True, an `avoid_` flag as False and each network in
        `CHARGING_NETWORK_IDS` at 1.

        Returns the planner's answer: its `status` and its `plans`, so far one, or
        none when there is no route. The status is "OK", "NO_ROUTE_FOUND" or
        "FAILED_TO_ARRIVE_ABOVE_TARGET", which in testing came with a plan that
        reaches a charging stop below `min_charger_arrival_soc`, or below the
        planner's own aim without one. A plan's `summary` has the drive, charging
        and total time in seconds, the distance in meters and the charge on arrival.
        Its `waypoints` are the origin, the stops and the charging stops the planner
        added. Those have a `charger`, and `isSystemAdded` true where the others
        have it false. Drive times don't account for traffic.
        """
        if not stops:
            raise RivianBadRequestError("A trip needs at least one stop")
        if not 0 <= min_arrival_soc <= 100:
            raise RivianBadRequestError("Minimum arrival charge must be 0 to 100")
        if (
            min_charger_arrival_soc is not None
            and not 0 <= min_charger_arrival_soc <= 100
        ):
            # the planner ignores one outside the range
            raise RivianBadRequestError("Charger arrival charge must be 0 to 100")
        if departure_time is not None and departure_time.tzinfo is None:
            raise RivianBadRequestError("Departure time needs a time zone")
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        variables: dict[str, Any] = {
            "vehicle": vehicle_id,
            "waypoints": [
                {"latitude": latitude, "longitude": longitude}
                for latitude, longitude in [origin, *stops]
            ],
            "targetArrivalSocPercent": min_arrival_soc,
        }
        variables |= {
            "startingSoc": starting_soc,
            "startingRangeMeters": starting_range_meters,
            "chargerArrivalSocPercent": min_charger_arrival_soc,
            "driveMode": drive_mode,
            "trailerProfile": trailer_profile,
            "hasAdapter": has_adapter,
        }
        if network_preferences:
            variables["networkPreferences"] = [
                {"networkId": network_id, "preference": preference}
                for network_id, preference in network_preferences.items()
            ]
        if any(
            avoid is not None for avoid in (avoid_tolls, avoid_ferries, avoid_highways)
        ):
            # the planner refuses route preferences without all three
            variables["routePreferences"] = {
                "avoidTolls": bool(avoid_tolls),
                "avoidFerries": bool(avoid_ferries),
                "avoidHighways": bool(avoid_highways),
            }
        if departure_time is not None:
            # in milliseconds: the planner takes seconds for a time in 1970
            variables["departureTime"] = int(departure_time.timestamp() * 1000)
        variables = {
            name: value for name, value in variables.items() if value is not None
        }
        graphql_json = {
            "operationName": "planTripWithMultiStopV2",
            "query": "query planTripWithMultiStopV2($waypoints: [RequestWaypointInput!]!, $vehicle: String!, $startingSoc: Float, $startingRangeMeters: Float, $targetArrivalSocPercent: Float, $chargerArrivalSocPercent: Float, $driveMode: DriveMode, $networkPreferences: [NetworkPreference!], $trailerProfile: TripPlanTrailerProfile, $hasAdapter: Boolean, $routePreferences: RoutePreferences, $departureTime: UnixTimestamp) { planTrip2(waypoints: $waypoints, vehicle: $vehicle, startingSoc: $startingSoc, startingRangeMeters: $startingRangeMeters, targetArrivalSocPercent: $targetArrivalSocPercent, chargerArrivalSocPercent: $chargerArrivalSocPercent, driveMode: $driveMode, networkPreferences: $networkPreferences, trailerProfile: $trailerProfile, hasAdapter: $hasAdapter, routePreferences: $routePreferences, departureTime: $departureTime) { plans { driveLegs { distanceMeters durationSeconds energyConsumptionKwh } waypoints { waypointType isSystemAdded requestWaypointsIndex latitude longitude charger { entityId name maxPowerKw chargeDurationSeconds adapterRequired } arrivalSOCPercent departureSOCPercent arrivalTimeUTC departureTimeUTC distanceFromOriginMeters } summary { destinationReachable socBelowLimitAtDestination totalChargeDurationSeconds totalDriveDurationSeconds totalDriveDistanceMeters totalTripDurationSeconds arrivalSOCPercent arrivalRangeMeters } } status } }",
            "variables": variables,
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            return data.get("data", {}).get("planTrip2") or {}
        return {}

    async def send_trip_to_vehicle(
        self,
        vehicle_id: str,
        origin: tuple[float, float],
        stops: list[tuple[str, float, float]],
        min_arrival_soc: int = 20,
    ) -> bool:
        """Send a trip to the vehicle's navigation, waking it if needed.

        `origin` is the vehicle's (latitude, longitude) and `stops` are (name,
        latitude, longitude) in order. The vehicle plans the route and charging
        stops itself, arriving with at least `min_arrival_soc` percent. The vehicle
        ignores it while navigating another trip, so end that one first.
        """
        if not stops:
            raise RivianBadRequestError("A trip needs at least one stop")
        if not 0 <= min_arrival_soc <= 100:
            raise RivianBadRequestError("Minimum arrival charge must be 0 to 100")
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        waypoints: list[dict[str, Any]] = [
            {
                "address": {
                    "name": name,
                    "latitude": latitude,
                    "longitude": longitude,
                    "address": "",
                    "addressSourceId": "",
                }
            }
            for name, latitude, longitude in [("Vehicle location", *origin), *stops]
        ]
        waypoints[-1]["minArrivalSoC"] = min_arrival_soc
        graphql_json = {
            "operationName": "sendTripToVehicle",
            "query": "mutation sendTripToVehicle($attrs: SendTripToVehicleInput!) { sendTripToVehicle(attrs: $attrs) }",
            "variables": {
                "attrs": {
                    "preferences": {
                        "avoidAdapterRequired": False,
                        "networks": [
                            {"networkId": network_id}
                            for network_id in CHARGING_NETWORK_IDS
                        ],
                    },
                    "requiresWakeup": True,
                    "routePreferences": {
                        "avoidFerries": False,
                        "avoidHighways": False,
                        "avoidTolls": False,
                    },
                    "vehicleId": vehicle_id,
                    "waypoints": waypoints,
                }
            },
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            return bool(data.get("data", {}).get("sendTripToVehicle"))
        return False

    async def end_trip(self, vehicle_id: str, user_id: str) -> bool:
        """End the trip the vehicle is navigating, waking it if needed.

        `user_id` is the signed-in user's id from `get_user_information`.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "SendUpdatedTrip",
            "query": "mutation SendUpdatedTrip($payload: String!, $meta: ParallaxMetaInput!) { sendParallaxPayload(payload: $payload, meta: $meta) { success } }",
            "variables": {
                "payload": encode_end_trip(user_id),
                "meta": {
                    "isVehicleModelOp": False,
                    "model": UPDATED_TRIP_MODEL,
                    "requiresWakeup": True,
                    "vehicleId": vehicle_id,
                },
            },
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            return bool(
                (data.get("data", {}).get("sendParallaxPayload") or {}).get("success")
            )
        return False

    async def start_gear_guard_live_stream(
        self,
        vehicle_id: str,
        camera: str = "front",
        *,
        identity_id: str,
        vehicle_key: str,
        private_key: str,
        device_id: str = "rivian-python-client",
        timeout: float = 40,
    ) -> dict[str, Any] | None:
        """Start a Gear Guard live stream and return its Kinesis WebRTC config.

        `camera` is a `parallax.GEAR_GUARD_CAMERAS` key. Needs Gear Guard video
        monitoring on and a paired phone; the vehicle serves one viewer at a time,
        about 3 minutes each and an hour a day. None if the start fails or no config
        arrives within `timeout` seconds (a sleeping vehicle may need longer).
        Raises RivianApiException if the vehicle refuses the stream, e.g. for a
        camera it doesn't have.
        """
        if camera not in GEAR_GUARD_CAMERAS:
            raise RivianBadRequestError(f"Unknown camera: {camera}")
        command_id = _command_id()
        config: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )

        def on_message(message: dict[str, Any]) -> None:
            data = (message.get("payload") or {}).get("data") or {}
            live = data.get("gearGuardLiveConfig") or {}
            if live.get("endpoint") and not config.done():
                config.set_result(live)

        def on_error(message: dict[str, Any]) -> None:
            payload = message.get("payload") or [{}]
            error = (payload if isinstance(payload, list) else [payload])[0]
            reason = (error.get("extensions") or {}).get("reason")
            if not config.done():
                config.set_exception(
                    RivianApiException(f"The vehicle refused the stream: {reason}")
                )

        # The cloud sends the config to the subscription whose commandId is the
        # start command's id, as hex
        unsubscribe = await self._start_subscription(
            {
                "operationName": "GearGuardLiveConfigSubscription",
                "query": "subscription GearGuardLiveConfigSubscription($vehicleId: String!, $commandId: String!) { gearGuardLiveConfig(vehicleId: $vehicleId, commandId: $commandId) { __typename endpoint channelArn role iceServers { __typename url username credential ttl } } }",
                "variables": {
                    "vehicleId": vehicle_id,
                    "commandId": uuid.UUID(command_id).hex,
                },
            },
            on_message,
            f"{vehicle_id} Gear Guard live config",
            on_error,
        )
        if not unsubscribe:
            return None
        try:
            if not await self.send_parallax_command(
                vehicle_id,
                START_LIVE_STREAMING_RVM,
                encode_live_streaming(camera, device_id),
                identity_id=identity_id,
                vehicle_key=vehicle_key,
                private_key=private_key,
                command_id=command_id,
            ):
                return None
            return await asyncio.wait_for(config, timeout)
        except TimeoutError:
            return None
        finally:
            await unsubscribe()
            # Read a refusal left on the future by an early return, or asyncio logs it
            if config.done() and not config.cancelled():
                config.exception()

    async def get_vehicle_ota_update_details(self, vehicle_id: str) -> ClientResponse:
        """Get vehicle OTA update details."""
        url = GRAPHQL_GATEWAY
        headers = self._headers(csrf=False)

        graphql_query = "query getOTAUpdateDetails($vehicleId:String!){getVehicle(id:$vehicleId){availableOTAUpdateDetails{url version locale}currentOTAUpdateDetails{url version locale}}}"

        graphql_json = {
            "operationName": "getOTAUpdateDetails",
            "query": graphql_query,
            "variables": {"vehicleId": vehicle_id},
        }

        return await self.__graphql_query(headers, url, graphql_json)

    @staticmethod
    def validate_vehicle_command(
        command: VehicleCommand | str, params: dict[str, Any] | None = None
    ) -> None:
        """Raise RivianBadRequestError if a command's params are invalid.

        Used by `send_vehicle_command`; `parallax.encode_vehicle_command` checks
        its params with the same rules.
        """
        if command == VehicleCommand.CHARGING_LIMITS:
            check_charge_limit(params)
        if command in HVAC_LEVEL_COMMANDS:
            check_hvac_level(params)
        if command == VehicleCommand.CABIN_PRECONDITIONING_SET_TEMP:
            check_temperature(params)

    async def send_vehicle_command(
        self,
        command: VehicleCommand | str,
        vehicle_id: str,
        phone_id: str,
        identity_id: str,
        vehicle_key: str,
        private_key: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> str | None:
        """Send a command to the vehicle.

        To generate a public/private key for commands, use the `utils.generate_key_pair` function.
        The public key will first need to be enrolled via the `enroll_phone` method, otherwise commands will fail.

        Certain commands may require additional details via the `params` mapping.
        Some known examples include:
          - `CABIN_HVAC_*`: params = {"level": 0..4} where 0 is off, 1 is on, 2 is low/level_1, 3 is medium/level_2 and 4 is high/level_3
          - `CABIN_PRECONDITIONING_SET_TEMP`: params = {"HVAC_set_temp": deg_C} where `deg_C` is a number between 16 and 29 or 0/63.5 for LO/HI, respectively
          - `CHARGING_LIMITS`: params = {"SOC_limit": 50..100}
        """
        self.validate_vehicle_command(command, params)
        if command == VehicleCommand.CABIN_PRECONDITIONING_SET_TEMP and params:
            # A copy, so the caller's params can be sent again
            params = params | {"HVAC_set_temp": str(params["HVAC_set_temp"])}

        command = str(command)
        timestamp = str(int(time.time()))
        hmac = generate_vehicle_command_hmac(
            command, timestamp, vehicle_key, private_key
        )

        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "sendVehicleCommand",
            "variables": {
                "attrs": {
                    "command": command,
                    "hmac": hmac,
                    "timestamp": str(timestamp),
                    "vasPhoneId": phone_id,
                    "deviceId": identity_id,
                    "vehicleId": vehicle_id,
                }
                | ({"params": params} if params else {})
            },
            "query": "mutation sendVehicleCommand($attrs: VehicleCommandAttributes!) { sendVehicleCommand(attrs: $attrs) { __typename id command state } }",
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            if status := data.get("data", {}).get("sendVehicleCommand", {}):
                return status.get("id")
        return None

    async def send_parallax_command(
        self,
        vehicle_id: str,
        rvm: str,
        payload: bytes,
        *,
        identity_id: str,
        vehicle_key: str,
        private_key: str,
        command_id: str | None = None,
    ) -> str | None:
        """Send a signed Parallax command to the vehicle, e.g. to unlock it.

        `rvm` and `payload` go together, e.g. `UNLOCK_RVM` and `encode_unlock()`
        from `rivian.parallax`. The keys are those of `send_vehicle_command`: a
        phone key enrolled with `enroll_phone`. In testing, a sleeping vehicle
        was woken by the request, so `WAKE_VEHICLE` wasn't needed first. The app
        sends body commands this way only to vehicles that list `PVS_BD_CMD` as
        available; how others respond is untested.

        Returns the command's id, a UUID (the given `command_id`, if any), once
        Rivian has accepted the command, or None if it didn't. That isn't the
        command done: follow it with `subscribe_for_parallax_command_state`.

        Raises `RivianBadRequestError` for a missing id or a `command_id` that
        isn't a UUID, and the usual `RivianApiException` if the request fails,
        which can be after Rivian has the command. Bad keys raise `ValueError`
        or a `cryptography` error before anything is sent.
        """
        if not (vehicle_id and rvm and identity_id):
            raise RivianBadRequestError(
                "A Parallax command needs a vehicle id, an RVM and an identity id"
            )
        command_id = _command_id(command_id)
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "SendRemoteCommand",
            "variables": {
                "vehicleId": vehicle_id,
                "model": rvm,
                "parallaxPayloadB64": encode_command(
                    vehicle_id,
                    rvm,
                    payload,
                    identity_id=identity_id,
                    vehicle_key=vehicle_key,
                    private_key=private_key,
                    command_id=command_id,
                ),
            },
            "query": "mutation SendRemoteCommand($vehicleId: String!, $model: String!, $parallaxPayloadB64: String!) { sendParallaxPayload(payload: $parallaxPayloadB64, meta: { vehicleId: $vehicleId model: $model isVehicleModelOp: true requiresWakeup: true } ) { success sequenceNumber } }",
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            sent = (data.get("data") or {}).get("sendParallaxPayload") or {}
            if sent.get("success"):
                return command_id
        return None

    async def send_vehicle_operation(
        self,
        vehicle_id: str,
        rvm: str,
        payload: bytes = b"",
        *,
        phone_id: bytes | None = None,
    ) -> bool:
        """Send a Parallax operation to the vehicle.

        An empty payload asks the vehicle to publish the current value of the RVM,
        anything else writes it. The request itself appears on the RVM, as an empty
        message for a read, followed by the vehicle's value once it answers; both can
        be received via `subscribe_for_parallax_messages`. Writes have been answered
        within seconds, reads not always. A return value of `True` only means the
        request was accepted, not that the vehicle has applied it.

        Unlike `send_vehicle_command`, this does not need an enrolled phone.
        """
        url = GRAPHQL_GATEWAY
        headers = self._headers()
        graphql_json = {
            "operationName": "SendVehicleOperation",
            "query": "mutation SendVehicleOperation($vehicleId: String!, $payload: String!) { sendVehicleOperation(vehicleId: $vehicleId, payload: $payload) { __typename ... on SendVehicleOperationSuccess { success } } }",
            "variables": {
                "vehicleId": vehicle_id,
                "payload": encode_vehicle_operation(
                    rvm, payload, phone_id or bytes(16)
                ),
            },
        }

        response = await self.__graphql_query(headers, url, graphql_json)
        if response.status == 200:
            data = await response.json()
            return bool(
                (data.get("data", {}).get("sendVehicleOperation") or {}).get("success")
            )
        return False

    async def request_climate_hold_status(self, vehicle_id: str) -> bool:
        """Ask the vehicle to publish its climate hold status."""
        return await self.send_vehicle_operation(vehicle_id, CLIMATE_HOLD_STATUS_RVM)

    async def set_climate_hold_duration(self, vehicle_id: str, minutes: int) -> bool:
        """Set how long a climate hold lasts.

        The duration must be 2 to 8 hours in 15 minute steps, which is what the
        Rivian app offers; its Android version seems to crash on any other value.

        This changes the setting only, it does not start a climate hold.
        """
        if minutes not in CLIMATE_HOLD_DURATIONS:
            raise RivianBadRequestError(
                "Climate hold duration must be 120 to 480 minutes in 15 minute steps"
            )
        return await self.send_vehicle_operation(
            vehicle_id,
            CLIMATE_HOLD_SETTING_RVM,
            encode_climate_hold_setting(minutes * 60),
        )

    async def subscribe_for_vehicle_updates(
        self,
        vehicle_id: str,
        callback: Callable[[dict[str, Any]], None],
        properties: set[str] | None = None,
        *,
        on_error: Callable[[dict[str, Any]], None] | None = None,
    ) -> Callable | None:
        """Open a web socket connection to receive updates.

        `on_error` gets the subscription's error messages, such as a field that
        fails GraphQL validation (the subscription then ends without data);
        without it they're only logged at debug level. It can be called more than
        once, including after each reconnect, which subscribes again, until the
        subscription is unsubscribed.
        """
        if not properties:
            properties = VEHICLE_STATES_SUBSCRIPTION_PROPERTIES

        payload = {
            "operationName": "VehicleState",
            "query": f"subscription VehicleState($vehicleID: String!) {{ vehicleState(id: $vehicleID) {self._build_vehicle_state_fragment(properties)} }}",
            "variables": {"vehicleID": vehicle_id},
        }
        return await self._start_subscription(
            payload, callback, f"{vehicle_id} vehicle updates", on_error
        )

    async def subscribe_for_departure_schedules(
        self,
        vehicle_id: str,
        callback: Callable[[dict[str, Any]], None],
        *,
        on_error: Callable[[dict[str, Any]], None] | None = None,
    ) -> Callable[[], Awaitable[None]] | None:
        """Open a web socket connection to receive departure schedules.

        The current schedules are sent right after subscribing.

        `on_error` gets the subscription's error messages, such as a field that
        fails GraphQL validation (the subscription then ends without data);
        without it they're only logged at debug level. It can be called more than
        once, including after each reconnect, which subscribes again, until the
        subscription is unsubscribed.
        """
        payload = {
            "operationName": "VehicleDepartureSchedules",
            "query": "subscription VehicleDepartureSchedules($vehicleId: String!) { vehicleDepartureSchedules(vehicleId: $vehicleId) { id name isEnabled occurrence { __typename ... on RepeatsWeekly { days startsAtMin skippedOn } } departureSettings { shouldOverrideChargeSchedule comfortSettings { cabinTempCelsius frontDefogDefrost surfaceHeatVentLevels { frontLeftSeat frontRightSeat rearLeftSeat rearRightSeat steeringWheel } } } } }",
            "variables": {"vehicleId": vehicle_id},
        }
        return await self._start_subscription(
            payload, callback, f"{vehicle_id} departure schedules", on_error
        )

    async def subscribe_for_parallax_messages(
        self,
        vehicle_id: str,
        callback: Callable[[dict[str, Any]], None],
        rvms: list[str] | None = None,
        *,
        on_error: Callable[[dict[str, Any]], None] | None = None,
    ) -> Callable[[], Awaitable[None]] | None:
        """Open a web socket connection to receive Parallax message updates.

        With `rvms` left as None, the subscription has no topic filter and
        the server sends every RVM topic for the vehicle, including ones with
        no decoder yet (`decode_parallax_message` returns None for those).
        Pass a list, e.g. `PARALLAX_RVMS`, to only receive those topics.

        `on_error` gets the subscription's error messages, such as a field that
        fails GraphQL validation (the subscription then ends without data);
        without it they're only logged at debug level. It can be called more than
        once, including after each reconnect, which subscribes again, until the
        subscription is unsubscribed.
        """
        variables: dict[str, Any] = {"vehicleId": vehicle_id}
        if rvms is not None:
            variables["rvms"] = rvms
        payload = {
            "operationName": "ParallaxMessages",
            "query": "subscription ParallaxMessages($vehicleId: String!, $rvms: [String!]) { parallaxMessages(vehicleId: $vehicleId, rvms: $rvms) { payload timestamp rvm } }",
            "variables": variables,
        }
        topics = "all Parallax RVMs" if rvms is None else f"{len(rvms)} Parallax RVMs"
        return await self._start_subscription(
            payload, callback, f"{vehicle_id} {topics}", on_error
        )

    async def subscribe_for_parallax_command_state(
        self,
        vehicle_id: str,
        command_id: str,
        callback: Callable[[dict[str, Any]], None],
    ) -> Callable[[], Awaitable[None]] | None:
        """Open a web socket connection to follow a `send_parallax_command`.

        The messages report the command's progress, up to its result; decode them
        with `parallax.decode_command_state_message`. Subscribe before sending the
        command: Rivian doesn't acknowledge a subscription, and states from before
        it may not be replayed.

        The last message has the progress "complete", but none comes if the
        vehicle can't be reached, so keep a timeout of your own. The subscription
        is kept, and resubscribed after a quiet minute or a reconnect (so a message
        may come more than once), until the returned function is awaited. Returns
        None if it couldn't subscribe, and raises `RivianBadRequestError` if
        `command_id` isn't a UUID.
        """
        command_id = _command_id(command_id)
        payload = {
            "operationName": "vehicleCommandStatePx",
            "query": "subscription vehicleCommandStatePx($vehicleId: String!, $commandId: String!) { vehicleCommandStatePx(vehicleId: $vehicleId, commandId: $commandId) { payload } }",
            "variables": {"vehicleId": vehicle_id, "commandId": command_id},
        }
        return await self._start_subscription(
            payload, callback, f"{vehicle_id} command {command_id}"
        )

    async def _start_subscription(
        self,
        payload: dict[str, Any],
        callback: Callable[[dict[str, Any]], None],
        description: str,
        on_error: Callable[[dict[str, Any]], None] | None = None,
    ) -> Callable[[], Awaitable[None]] | None:
        """Connect the web socket if needed and start a subscription.

        Returns the unsubscribe function, or None (after logging why) on failure.
        """
        reason: str | Exception
        self._starting_subscriptions += 1
        try:
            try:
                ws_monitor = await self._ws_connect()
                # Ends early if the connection closes, e.g. when rate limited
                if await ws_monitor.wait_for_ack() and (
                    unsubscribe := await ws_monitor.start_subscription(
                        payload, callback, on_error=on_error
                    )
                ):
                    _LOGGER.debug("Subscribed to %s", description)
                    return unsubscribe
                if backoff_reason := ws_monitor.backoff_reason:
                    reason = f"the web socket connection {backoff_reason}"
                elif close_message := ws_monitor.close_message:
                    reason = f"the web socket connection closed ({close_message})"
                else:
                    reason = "the web socket connection closed"
            finally:
                self._starting_subscriptions -= 1
        except asyncio.CancelledError:
            # Cancelled before there's an unsubscribe handle
            try:
                async with asyncio.timeout(5):
                    await self._close_unused_ws()
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - keep the cancellation
                _LOGGER.warning(
                    "Couldn't close the web socket after a cancelled subscribe"
                )
            raise
        except Exception as ex:  # pylint: disable=broad-except # noqa: BLE001
            reason = ex
        # Expected while backing off, so less severe than other failures
        _LOGGER.log(
            logging.WARNING if self.ws_backoff_remaining else logging.ERROR,
            "Unable to subscribe to %s: %s",
            description,
            reason,
        )
        await self._close_unused_ws()
        return None

    async def _close_unused_ws(self) -> None:
        """Close the web socket unless something is on it or still starting on it."""
        if (
            self._ws_monitor
            and not self._ws_monitor.has_subscriptions
            and not self._starting_subscriptions
        ):
            await self._ws_monitor.close()

    async def _ws_connect(self) -> WebSocketMonitor:
        """Connect the web socket if needed and return its monitor."""

        async def connection_init(websocket: ClientWebSocketResponse[bool]) -> None:
            await websocket.send_json(
                {
                    "payload": {
                        "client-name": APOLLO_CLIENT_NAME,
                        "client-version": "1.13.0-1494",
                        "dc-cid": f"m-ios-{uuid.uuid4()}",
                        "u-sess": self._user_session_token,
                    },
                    "type": "connection_init",
                }
            )

        async with self._ws_connect_lock:
            if not self._ws_monitor:
                self._ws_monitor = WebSocketMonitor(
                    self,
                    GRAPHQL_WEBSOCKET,
                    connection_init,
                    backoff_key=self._user_session_token,
                )
            ws_monitor = self._ws_monitor
            # Includes a connection that's closing: it's replaced once the close
            # is done
            if not ws_monitor.connected:
                # A backoff only holds off new connections, not an open one
                if remaining := ws_monitor.backoff_remaining:
                    raise RivianApiException(
                        "the web socket is waiting to reconnect "
                        f"({remaining:.0f} seconds left)"
                    )
                await ws_monitor.new_connection(True)
            if ws_monitor.monitor is None or ws_monitor.monitor.done():
                await ws_monitor.start_monitor()
            return ws_monitor

    async def __graphql_query(
        self, headers: dict[str, str], url: str, body: dict[str, Any]
    ) -> ClientResponse:
        """Execute and return arbitrary graphql query."""
        if self._session is None:
            self._session = aiohttp.ClientSession()
            self._close_session = True

        if "dc-cid" not in headers:
            headers["dc-cid"] = f"m-ios-{uuid.uuid4()}"

        try:
            async with asyncio.timeout(self.request_timeout):
                response = await self._session.request(
                    "POST",
                    url,
                    json=body,
                    headers=headers,
                )
        except TimeoutError as exception:
            raise RivianApiException(
                "Timeout occurred while connecting to Rivian API."
            ) from exception
        except (aiohttp.ClientError, socket.gaierror) as exception:
            raise RivianApiException(
                "Error occurred while communicating with Rivian."
            ) from exception

        try:
            response_json = await response.json()
        except (aiohttp.ContentTypeError, ValueError) as exception:
            raise RivianApiException(
                f"Rivian sent a response that isn't JSON (HTTP {response.status})",
                response.status,
            ) from exception
        if not isinstance(response_json, dict):
            raise RivianApiException(
                "Rivian sent an unexpected response", response.status, response_json
            )
        if errors := response_json.get("errors"):
            for error in errors:
                if extensions := error.get("extensions"):
                    code = extensions.get("code")
                    if (code, extensions.get("reason")) == (
                        "NOT_FOUND",
                        "INVALID_CLIENT",
                    ):
                        raise RivianClientRejectedError(response.status, response_json)
                    if (code, extensions.get("reason")) in (
                        ("BAD_USER_INPUT", "INVALID_OTP"),
                        ("UNAUTHENTICATED", "OTP_TOKEN_EXPIRED"),
                    ):
                        raise RivianInvalidOTP(response.status, response_json)
                    if (code, extensions.get("reason")) == (
                        "CONFLICT",
                        "ENROLL_PHONE_LIMIT_REACHED",
                    ):
                        raise RivianPhoneLimitReachedError(
                            response.status, response_json
                        )
                    if err_cls := ERROR_CODE_CLASS_MAP.get(code):
                        if response_json.get("data") is not None:
                            # The errors only: the data can hold account details
                            _LOGGER.warning(
                                "(%s, %s): %s", response.status, code, errors
                            )
                            return response
                        raise err_cls(response.status, response_json)
            raise RivianApiException(
                "Error occurred while reading the graphql response from Rivian.",
                response.status,
                # The errors only: the data can hold locations
                {"errors": errors},
            )

        return response

    async def close(self) -> None:
        """Close open client session."""
        if self._ws_monitor:
            await self._ws_monitor.close()
        if self._session and self._close_session:
            await self._session.close()

    async def __aenter__(self) -> Self:
        """Async enter.
        Returns:
            The Rivian object.
        """
        return self

    async def __aexit__(self, *_exc_info) -> None:
        """Async exit.
        Args:
            _exc_info: Exec type.
        """
        await self.close()

    def _build_vehicle_state_fragment(
        self, properties: set[str], template_map: dict[str, str] = TEMPLATE_MAP
    ) -> str:
        """Build GraphQL vehicle state fragment from properties."""
        frag = " ".join(
            f"{p} {template_map.get(p, VALUE_TEMPLATE)}" for p in properties
        )
        return f"{{ {frag} }}"
