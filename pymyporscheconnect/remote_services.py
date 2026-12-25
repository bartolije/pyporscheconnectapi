"""Trigger remote services on a vehicle."""

from __future__ import annotations

import asyncio
import logging
from enum import StrEnum as _StrEnum
from hashlib import pbkdf2_hmac, sha512
from typing import TYPE_CHECKING, Any

from .exceptions import (
    PorscheCaptchaRequiredError,
    PorscheExceptionError,
    PorscheRemoteServiceError,
    PorscheWrongCredentialsError,
)
from .retry import TRANSPORT_ERRORS

if TYPE_CHECKING:
    from .vehicle import PorscheVehicle
_LOGGER = logging.getLogger(__name__)

#: time in seconds between receiving status and polling for update
_POLLING_DELAY = 1

#: the delay grows by one second per poll up to this many seconds: a command
#: takes seconds when the car is awake and minutes when it has to be woken up
_POLLING_MAX_DELAY = 5

#: after this many seconds of waiting, poll only every _POLLING_SLOW_DELAY seconds
_POLLING_SLOW_AFTER = 30
_POLLING_SLOW_DELAY = 15

#: maximum number of seconds to wait for the server to return a positive answer
_POLLING_TIMEOUT = 240

#: maximum number of seconds for the status refresh that follows a command
_REFRESH_TIMEOUT = 30


def _is_transient(exc: PorscheExceptionError) -> bool:
    """Return True when polling a command again can still succeed."""
    if isinstance(exc, PorscheWrongCredentialsError | PorscheCaptchaRequiredError):
        return False
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        return code == 429 or code >= 500
    # No HTTP status: a network failure, or a page that is not JSON.
    return isinstance(exc.__cause__, (*TRANSPORT_ERRORS, ValueError))


def _pin_hash(pin: str, challenge: str, user_challenge: str | None) -> str:
    """Hash the PIN the way the My Porsche app does, salted when the server asks for it."""
    if user_challenge is None:
        secret = bytes.fromhex(pin + challenge)
    else:
        secret = pbkdf2_hmac("sha512", pin.encode(), bytes.fromhex(user_challenge), 100_000, 64) + bytes.fromhex(challenge)
    return sha512(secret).hexdigest().upper()


class StrEnum(_StrEnum):
    """A string enumeration. All members are compared via `upper()`. Defaults to UNKNOWN."""

    @classmethod
    def _missing_(cls, value: object) -> StrEnum:
        has_unknown = False
        for member in cls:
            if member.value.upper() == "UNKNOWN":
                has_unknown = True
            if member.value.upper() == str(value).upper():
                return member
        if has_unknown:
            _LOGGER.warning("'%s' is not a valid '%s'", value, cls.__name__)
            return cls["UNKNOWN"]
        msg = f"'{value}' is not a valid {cls.__name__}"
        raise ValueError(msg)


class ExecutionState(StrEnum):
    """Enumeration of possible states of the execution of a remote service."""

    PERFORMED = "PERFORMED"
    ERROR = "ERROR"
    UNKNOWN = "UNKNOWN"


class RemoteServiceStatus:
    """Wraps the status of the execution of a remote service."""

    def __init__(self, response: dict[str, Any], status_id: str | None = None) -> None:
        """Construct a new object from a dict."""
        # `response` must be a dict shaped like `{"status": {"result": "..."}}`.
        # Callers passing a bare result code (e.g. "PERFORMED") would silently
        # land in the UNKNOWN state because `"status" in "PERFORMED"` is False.
        details = response.get("status") if isinstance(response, dict) else None
        status = details.get("result") if isinstance(details, dict) else None

        self.status = status
        # Not ExecutionState(status): it warns on every value outside the enum,
        # and a pending command is polled many times.
        self.state = ExecutionState.__members__.get(str(status).upper(), ExecutionState.UNKNOWN)
        self.details = response
        self.status_id = status_id


class RemoteServices:
    """Trigger remote services on a vehicle."""

    def __init__(self, vehicle: PorscheVehicle) -> None:
        """Initialise the Remote Services on a Porsche Connect vehicle."""
        self._vehicle = vehicle
        self._connection = vehicle.connection

    async def flash_indicators(
        self,
    ) -> RemoteServiceStatus:
        """Remote service for flashing the indicators briefly."""
        _LOGGER.debug("Requesting vehicle %s to flash indicators.", self._vehicle.vin)

        payload = {
            "key": "HONK_FLASH",
            "payload": {
                "mode": "FLASH",
                "spin": None,
            },
        }

        return await self._send_command(payload)

    async def honk_and_flash_indicators(
        self,
    ) -> RemoteServiceStatus:
        """Remote service for honking and flashing the indicators briefly."""
        _LOGGER.debug(
            "Requesting vehicle %s to honk and flash indicators.",
            self._vehicle.vin,
        )

        payload = {
            "key": "HONK_FLASH",
            "payload": {
                "mode": "HONK_AND_FLASH",
                "spin": None,
            },
        }

        return await self._send_command(payload)

    async def climatise_on(
        self,
        *,
        target_temperature: float = 293.15,
        front_left: bool | None = None,
        front_right: bool | None = None,
        rear_left: bool | None = None,
        rear_right: bool | None = None,
    ) -> RemoteServiceStatus:
        """Remote service for turning climatisation on.

        A seat zone left to None keeps what the vehicle last reported.
        """
        _LOGGER.debug("Starting remote climatisation for %s", self._vehicle.vin)

        current = self._vehicle.seat_heating or {}
        zones = {"frontLeft": front_left, "frontRight": front_right, "rearLeft": rear_left, "rearRight": rear_right}

        payload = {
            "key": "REMOTE_CLIMATIZER_START",
            "payload": {
                "spin": None,
                "climateZonesEnabled": {zone: current.get(zone) is True if on is None else on for zone, on in zones.items()},
                "targetTemperature": target_temperature,
            },
        }

        return await self._send_command(payload)

    async def climatise_off(
        self,
    ) -> RemoteServiceStatus:
        """Remote service for turning climatisation off."""
        _LOGGER.debug("Stopping remote climatisation for %s", self._vehicle.vin)

        payload = {"key": "REMOTE_CLIMATIZER_STOP", "payload": {}}

        return await self._send_command(payload)

    async def direct_charge_on(
        self,
    ) -> RemoteServiceStatus:
        """Remote service for turning direct charging on."""
        _LOGGER.debug("Enabling direct charging for %s", self._vehicle.vin)

        payload = {"key": "DIRECT_CHARGING_START", "payload": {"spin": None}}

        return await self._send_command(payload)

    async def direct_charge_off(
        self,
    ) -> RemoteServiceStatus:
        """Remote service for turning direct charging off."""
        _LOGGER.debug("Disabling direct charging for %s", self._vehicle.vin)
        payload = {"key": "DIRECT_CHARGING_STOP", "payload": {"spin": None}}
        return await self._send_command(payload)

    async def hibernation_on(self) -> RemoteServiceStatus:
        """Pause communication with the car, for a long stay in the garage."""
        _LOGGER.debug("Starting hibernation mode for %s", self._vehicle.vin)
        return await self._send_command({"key": "HIBERNATION_MODE_START", "payload": {}})

    async def hibernation_off(self) -> RemoteServiceStatus:
        """Resume communication with the car."""
        _LOGGER.debug("Stopping hibernation mode for %s", self._vehicle.vin)
        return await self._send_command({"key": "HIBERNATION_MODE_STOP", "payload": {}})

    async def set_ac_charging_current_limit(self, amperes: int) -> RemoteServiceStatus:
        """Limit the AC charging current, in amperes.

        The values a car accepts come with its capabilities, in the metadata of
        CHARGING_SETTINGS_AC_CURRENT_LIMIT_EDIT.
        """
        _LOGGER.debug("Setting AC charging current limit for %s", self._vehicle.vin)
        payload = {
            "key": "CHARGING_SETTINGS_AC_CURRENT_LIMIT_EDIT",
            "payload": {"acChargingCurrentLimitA": int(amperes), "spin": None},
        }
        return await self._send_command(payload)

    async def lock_vehicle(
        self,
    ) -> RemoteServiceStatus:
        """Remote service for locking a vehicle."""
        _LOGGER.debug("Locking vehicle %s", self._vehicle.vin)
        payload = {"key": "LOCK", "payload": {"spin": None}}
        return await self._send_command(payload)

    async def unlock_vehicle(
        self,
        pin: str,
    ) -> RemoteServiceStatus:
        """Remote service for unlocking a vehicle."""
        _LOGGER.debug("Unlocking vehicle %s", self._vehicle.vin)

        # Before asking for a challenge: a malformed PIN must not use up a try.
        if not (pin.isascii() and pin.isdigit()):
            # Never echo the PIN: only say what is wrong with its form.
            msg = "The PIN must be made of digits"
            raise PorscheRemoteServiceError(msg)

        challenge, user_challenge = await self._get_challenge()

        if not challenge:
            msg = "The vehicle returned no PIN challenge"
            raise PorscheRemoteServiceError(msg)
        try:
            pinhash = await asyncio.to_thread(_pin_hash, pin, challenge, user_challenge)
        except ValueError:
            msg = "The PIN and its challenge cannot be hashed: check the number of digits"
            raise PorscheRemoteServiceError(msg) from None

        payload = {
            "key": "UNLOCK",
            "payload": {"spin": {"challenge": challenge, "hash": pinhash}},
        }

        return await self._send_command(payload)

    async def set_target_soc(
        self,
        target_soc: int | None = None,
    ) -> RemoteServiceStatus:
        """Remote service for setting target state of charge."""
        if "DEPARTURES" in self._vehicle.data:
            return await self.update_charging_setting(target_soc)
        return await self.update_charging_profile(minimum_charge_level=target_soc)

    async def update_charging_setting(
        self,
        target_soc: int | None = None,
    ) -> RemoteServiceStatus:
        """Remote service for altering a charging settings."""
        if target_soc is not None:
            target_soc = min(max(int(target_soc), 25), 100)

        return await self._update_charging_setting(target_soc)

    async def update_charging_profile(
        self,
        profile_id: int | None = None,
        minimum_charge_level: int | None = None,
    ) -> RemoteServiceStatus:
        """Remote service for altering a charging profile."""
        chargingprofileslist = (self._vehicle.data.get("CHARGING_PROFILES") or {}).get("list")
        # Ids only: a profile carries the place where the car charges.
        _LOGGER.debug("Charging profiles: %s", [p.get("id") for p in chargingprofileslist or []])
        if not chargingprofileslist:
            msg = "The vehicle reports no charging profile"
            raise PorscheRemoteServiceError(msg)

        if profile_id is not None and profile_id not in [p.get("id") for p in chargingprofileslist]:
            msg = f"The vehicle has no charging profile {profile_id}"
            raise PorscheRemoteServiceError(msg)

        if profile_id is None:
            # Find active charging profile
            profile_id = next((p["id"] for p in chargingprofileslist if p.get("isEnabled") is True), None)
            if profile_id is None:
                msg = "The vehicle has no active charging profile"
                raise PorscheRemoteServiceError(msg)

        _LOGGER.debug("Active profile id: %s", profile_id)

        if minimum_charge_level is not None:
            minimum_charge_level = min(max(int(minimum_charge_level), 25), 100)
            # A copy: the vehicle data must not change if the command fails.
            chargingprofileslist = [p | {"minSoc": minimum_charge_level} if p["id"] == profile_id else p for p in chargingprofileslist]

        return await self._update_charging_profile(chargingprofileslist)

    async def _get_challenge(
        self,
    ) -> tuple[str | None, str | None]:
        payload = {"key": "SPIN_CHALLENGE", "payload": {"spin": None}}

        _LOGGER.debug("Requesting challenge for %s", self._vehicle.vin)

        response = await self._connection.post(
            f"/connect/v1/vehicles/{self._vehicle.vin}/commands",
            json=payload,
        )

        data = (response or {}).get("data") or {}
        return data.get("challenge"), data.get("userChallenge")

    async def _update_charging_profile(
        self,
        chargingprofileslist: list[dict[str, Any]],
    ) -> RemoteServiceStatus:
        payload = {
            "key": "CHARGING_PROFILES_EDIT",
            "payload": {"list": chargingprofileslist},
        }
        _LOGGER.debug("Updating charging profile for %s.", self._vehicle.vin)

        return await self._send_command(payload)

    async def _update_charging_setting(
        self,
        target_soc: int | None = None,
    ) -> RemoteServiceStatus:
        payload = {
            "key": "CHARGING_SETTINGS_EDIT",
            "payload": {
                "targetSoc": target_soc,
                "spin": None,
            },
        }

        _LOGGER.debug("Updating charging settings for %s.", self._vehicle.vin)

        return await self._send_command(payload)

    async def _send_command(
        self,
        payload: dict[str, Any],
    ) -> RemoteServiceStatus:
        # Not the payload: for UNLOCK it carries a hash a 4-digit PIN can be recovered from.
        _LOGGER.debug("Executing remote command %s", payload.get("key"))

        response = await self._connection.post(
            f"/connect/v1/vehicles/{self._vehicle.vin}/commands",
            json=payload,
        )

        if isinstance(response, dict) and response:
            status = response.get("status")
            status = status if isinstance(status, dict) else {}
            status_id = status.get("id")
            result_code = status.get("result")
        else:
            msg = "Did not receive response for remote service request"
            raise PorscheRemoteServiceError(
                msg,
            )

        _LOGGER.debug("Got result: %s (%s)", result_code, status_id)

        # For an immediate (non-ACCEPTED) result, wrap the bare result code in
        # the same dict shape the polling endpoint returns so the constructor
        # can extract it the same way — otherwise `state` would silently stay
        # UNKNOWN for PERFORMED/ERROR replies.
        if status_id and result_code == "ACCEPTED":
            status = await self._block_until_done(status_id)
        else:
            status = RemoteServiceStatus({"status": {"result": result_code}})
            # Only PERFORMED is a success: an unreadable answer must not read as "locked".
            if status.state != ExecutionState.PERFORMED:
                msg = f"Remote service failed with state '{response}'"
                raise PorscheRemoteServiceError(msg)

        await asyncio.sleep(_POLLING_DELAY)
        # A post-command status refresh is best-effort: the command itself
        # already succeeded, so a transient API hiccup here must not mask that.
        try:
            async with asyncio.timeout(_REFRESH_TIMEOUT):
                await self._vehicle.get_stored_overview()
        except (PorscheExceptionError, TimeoutError) as exc:
            _LOGGER.debug(
                "Post-command status refresh failed for %s: %s",
                self._vehicle.vin,
                exc,
            )

        return status

    async def _block_until_done(self, status_id: str) -> RemoteServiceStatus:
        """Keep polling the server until we get a final answer.

        :raises PorscheRemoteServiceError: on ERROR, or with no final answer before _POLLING_TIMEOUT
        """
        status = None
        delay: float = _POLLING_DELAY
        waited = 0.0
        try:
            async with asyncio.timeout(_POLLING_TIMEOUT):
                while True:
                    await asyncio.sleep(delay)
                    waited += delay
                    delay = _POLLING_SLOW_DELAY if waited >= _POLLING_SLOW_AFTER else min(delay + _POLLING_DELAY, _POLLING_MAX_DELAY)
                    try:
                        status = await self._get_remote_service_status(status_id)
                    except PorscheExceptionError as exc:
                        # The command is already accepted: a failed poll says nothing about it.
                        if not _is_transient(exc):
                            raise
                        _LOGGER.debug("Could not poll '%s', trying again: %s", status_id, exc)
                        delay = max(delay, exc.retry_after or 0)
                        continue
                    _LOGGER.debug("Current state of '%s' is: %s", status_id, status.state.value)
                    if status.state == ExecutionState.ERROR:
                        msg = f"Remote service failed with state '{status.details}'"
                        raise PorscheRemoteServiceError(msg)
                    if status.state != ExecutionState.UNKNOWN:
                        return status
        except TimeoutError:
            current_state = status.state.value if status is not None else "Unknown"
            msg = f"Did not receive remote service result for '{status_id}' in {_POLLING_TIMEOUT} seconds. Current state: {current_state}"
            raise PorscheRemoteServiceError(msg) from None

    async def _get_remote_service_status(self, status_id: str) -> RemoteServiceStatus:
        """Return execution status of the last remote service that was triggered."""
        _LOGGER.debug("Getting remote service status for '%s'", status_id)
        status_msg = await self._connection.get(
            f"/connect/v1/vehicles/{self._vehicle.vin}/commands/{status_id}",
        )
        _LOGGER.debug("Got status message %s for '%s'", status_msg, status_id)
        return RemoteServiceStatus(status_msg, status_id=status_id)
