"""Trigger remote services on a vehicle."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from enum import StrEnum as _StrEnum
from hashlib import sha512
from typing import TYPE_CHECKING, Any

from .exceptions import PorscheExceptionError, PorscheRemoteServiceError

if TYPE_CHECKING:
    from .vehicle import PorscheVehicle
_LOGGER = logging.getLogger(__name__)

#: time in seconds between receiving status and polling for update
_POLLING_DELAY = 1

#: the delay grows by one second per poll up to this many seconds: a command
#: takes seconds when the car is awake and minutes when it has to be woken up
_POLLING_MAX_DELAY = 5

#: maximum number of seconds to wait for the server to return a positive answer
_POLLING_TIMEOUT = 240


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
        status = None
        if isinstance(response, dict) and "status" in response:
            status = response.get("status", {}).get("result")

        self.status = status
        # Tolerate result codes outside the enum (e.g. "REJECTED" if the API
        # ever introduces one) rather than raising during construction.
        try:
            self.state = ExecutionState(status or "UNKNOWN")
        except ValueError:
            self.state = ExecutionState.UNKNOWN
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
        front_left: bool = False,
        front_right: bool = False,
        rear_left: bool = False,
        rear_right: bool = False,
    ) -> RemoteServiceStatus:
        """Remote service for turning climatisation on."""
        _LOGGER.debug("Starting remote climatisation for %s", self._vehicle.vin)

        payload = {
            "key": "REMOTE_CLIMATIZER_START",
            "payload": {
                "spin": None,
                "climateZonesEnabled": {
                    "frontLeft": front_left,
                    "frontRight": front_right,
                    "rearLeft": rear_left,
                    "rearRight": rear_right,
                },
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

        challenge = await self._get_challenge()

        if not challenge:
            msg = "The vehicle returned no PIN challenge"
            raise PorscheRemoteServiceError(msg)
        try:
            pinhash = sha512(bytes.fromhex(pin + challenge)).hexdigest().upper()
        except ValueError:
            # Never echo the PIN: only say what is wrong with its form.
            msg = "The PIN must be made of digits"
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
        _LOGGER.debug("Charging profile list: %s", chargingprofileslist)
        if not chargingprofileslist:
            msg = "The vehicle reports no charging profile"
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
            for i, item in enumerate(chargingprofileslist):
                if profile_id == item["id"]:
                    item["minSoc"] = minimum_charge_level
                    chargingprofileslist[i] = item

        return await self._update_charging_profile(chargingprofileslist)

    async def _get_challenge(
        self,
    ) -> str | None:
        payload = {"key": "SPIN_CHALLENGE", "payload": {"spin": None}}

        _LOGGER.debug("Requesting challenge for %s", self._vehicle.vin)

        response = await self._connection.post(
            f"/connect/v1/vehicles/{self._vehicle.vin}/commands",
            json=payload,
        )

        return ((response or {}).get("data") or {}).get("challenge")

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
            status = response.get("status") or {}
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
            # Same outcome as an ERROR reached through polling.
            if status.state == ExecutionState.ERROR:
                msg = f"Remote service failed with state '{response}'"
                raise PorscheRemoteServiceError(msg)

        await asyncio.sleep(_POLLING_DELAY)
        # A post-command status refresh is best-effort: the command itself
        # already succeeded, so a transient API hiccup here must not mask that.
        try:
            await self._vehicle.get_stored_overview()
        except PorscheExceptionError as exc:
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
        fail_after = dt.datetime.now(dt.UTC) + dt.timedelta(
            seconds=_POLLING_TIMEOUT,
        )
        status = None
        delay = _POLLING_DELAY
        while dt.datetime.now(dt.UTC) < fail_after:
            await asyncio.sleep(delay)
            delay = min(delay + _POLLING_DELAY, _POLLING_MAX_DELAY)
            status = await self._get_remote_service_status(status_id)
            _LOGGER.debug("Current state of '%s' is: %s", status_id, status.state.value)
            if status.state == ExecutionState.ERROR:
                msg = f"Remote service failed with state '{status.details}'"
                raise PorscheRemoteServiceError(
                    msg,
                )
            if status.state != ExecutionState.UNKNOWN:
                return status
        current_state = "Unknown"
        if status is not None:
            current_state = status.state.value
        msg = f"Did not receive remote service result for '{status_id}' in {_POLLING_TIMEOUT} seconds. Current state: {current_state}"
        raise PorscheRemoteServiceError(
            msg,
        )

    async def _get_remote_service_status(self, status_id: str) -> RemoteServiceStatus:
        """Return execution status of the last remote service that was triggered."""
        _LOGGER.debug("Getting remote service status for '%s'", status_id)
        status_msg = await self._connection.get(
            f"/connect/v1/vehicles/{self._vehicle.vin}/commands/{status_id}",
        )
        _LOGGER.debug("Got status message %s for '%s'", status_msg, status_id)
        return RemoteServiceStatus(status_msg, status_id=status_id)
