"""Accesses Porsche Connect account and retrieves connected vehicles."""

from __future__ import annotations

import logging
from typing import Any

from pymyporscheconnect.connection import Connection
from pymyporscheconnect.const import AFTERSALES_BASE_URL
from pymyporscheconnect.vehicle import PorscheVehicle

_LOGGER = logging.getLogger(__name__)


class PorscheConnectAccount:
    """Establishes a connection to a Porsche Connect account."""

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        token: dict[str, Any] | None = None,
        connection: Connection | None = None,
    ) -> None:
        """Initialize the account."""
        self.vehicles: list[PorscheVehicle] = []
        self.token = token
        if connection is None:
            self.connection = Connection(username, password, token=token)
        else:
            self.connection = connection

    async def _init_vehicles(self) -> None:
        """Initialize vehicles from API endpoint."""
        _LOGGER.debug("Building vehicle list")

        if self.connection is not None:
            vehicle_list = await self.connection.get("/connect/v1/vehicles")

            vehicles = []
            for vehicle in vehicle_list:
                _LOGGER.debug("Got vehicle %s", vehicle.get("modelName"))
                v = PorscheVehicle(
                    vin=vehicle["vin"],
                    data=vehicle,
                    status={},
                    connection=self.connection,
                )
                vehicles.append(v)

            # Assigned in one step: concurrent or forced calls must not stack duplicates.
            self.vehicles = vehicles
            self.token = self.connection.token

    async def get_vehicles(self, *, force_init: bool = False) -> list[PorscheVehicle]:
        """Retrieve available vehicles from API endpoints."""
        _LOGGER.debug("Retrieving vehicle list")

        if len(self.vehicles) == 0 or force_init:
            await self._init_vehicles()

        return self.vehicles

    async def get_vehicle(self, vin: str) -> PorscheVehicle | None:
        """Retrieve vehicle data from API endpoints."""
        if len(self.vehicles) == 0:
            await self._init_vehicles()
        filtered = [v for v in self.vehicles if v.vin == vin]
        if len(filtered) > 0:
            return filtered[0]
        return None

    async def _get_aftersales(self, path: str, country: str, language: str) -> Any:
        """GET an after-sales path.

        ``country`` is an ISO 3166-1 alpha-2 code ("FR"), ``language`` a
        language tag ("fr", "en-GB"): the API requires it and writes its
        texts in it.
        """
        return await self.connection.get(
            f"{AFTERSALES_BASE_URL}{path}",
            headers={"x-country": country.upper(), "Accept-Language": language},
        )

    async def get_recall_campaigns(self, country: str, language: str = "en") -> list[dict[str, Any]]:
        """Return the open manufacturer recall campaigns, one entry per vehicle.

        Each entry holds ``vin``, ``campaignsCount``, ``showingRecallEnabled``
        and ``campaigns`` (``id``, ``title``, ``description``, ``remedy``,
        ``safetyRisk``, ``publicationDate``…).
        """
        return await self._get_aftersales(f"/recallreminder/{country.lower()}/campaigns", country, language)

    async def get_service_appointments(self, country: str, language: str = "en") -> list[dict[str, Any]]:
        """Return the service appointments booked with a Porsche Centre."""
        return (await self._get_aftersales("/servicebooking/appointments", country, language)).get("appointments") or []

    async def get_maintenance_history_availability(self, country: str, language: str = "en") -> list[dict[str, Any]]:
        """Return the vehicles that have a digital maintenance history.

        shortcut: availability only; the history itself needs a route not seen
        in a capture yet, to add with a car that has one.
        """
        return (await self._get_aftersales(f"/service-history/{country.lower()}/availabilities", country, language)).get("vehicles") or []
