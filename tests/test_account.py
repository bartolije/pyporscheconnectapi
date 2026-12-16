"""Tests for pymyporscheconnect.account.PorscheConnectAccount."""

from __future__ import annotations

import httpx
import pytest
import respx

from pymyporscheconnect.account import PorscheConnectAccount
from pymyporscheconnect.connection import Connection
from pymyporscheconnect.const import AFTERSALES_BASE_URL, API_BASE_URL, TOKEN_URL
from pymyporscheconnect.exceptions import PorscheExceptionError
from pymyporscheconnect.vehicle import PorscheVehicle


@pytest.fixture
def api_routes():
    """respx router for the Porsche app API base URL."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        yield router


@pytest.mark.asyncio
async def test_get_vehicles_parses_payload_into_porsche_vehicles(
    authed_connection: Connection,
    api_routes,
):
    """`get_vehicles()` calls /connect/v1/vehicles and parses each entry."""
    payload = [
        {"vin": "WP0ZZZY1ZZS000001", "modelName": "Taycan"},
        {"vin": "WP0ZZZ99ZTS000002", "modelName": "911"},
    ]
    api_routes.get("/connect/v1/vehicles").mock(
        return_value=httpx.Response(200, json=payload),
    )

    account = PorscheConnectAccount(connection=authed_connection)
    vehicles = await account.get_vehicles()

    assert len(vehicles) == 2
    assert all(isinstance(v, PorscheVehicle) for v in vehicles)
    assert {v.vin for v in vehicles} == {"WP0ZZZY1ZZS000001", "WP0ZZZ99ZTS000002"}
    assert vehicles[0].connection is authed_connection


@pytest.mark.asyncio
async def test_get_vehicles_caches_after_first_call(
    authed_connection: Connection,
    api_routes,
):
    """A second call doesn't refetch unless force_init=True."""
    route = api_routes.get("/connect/v1/vehicles").mock(
        return_value=httpx.Response(200, json=[{"vin": "V1", "modelName": "Taycan"}]),
    )

    account = PorscheConnectAccount(connection=authed_connection)
    await account.get_vehicles()
    await account.get_vehicles()

    assert route.call_count == 1

    await account.get_vehicles(force_init=True)
    assert route.call_count == 2


@pytest.mark.asyncio
async def test_get_vehicle_resolves_specific_vin(
    authed_connection: Connection,
    api_routes,
):
    """`get_vehicle(vin)` returns the matching PorscheVehicle (or None)."""
    api_routes.get("/connect/v1/vehicles").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"vin": "V1", "modelName": "Taycan"},
                {"vin": "V2", "modelName": "Macan"},
            ],
        ),
    )

    account = PorscheConnectAccount(connection=authed_connection)
    v = await account.get_vehicle("V2")
    assert v is not None
    assert v.vin == "V2"
    assert v.model_name == "Macan"

    missing = await account.get_vehicle("V404")
    assert missing is None


@pytest.mark.asyncio
async def test_get_vehicles_propagates_auth_failure(
    authed_connection: Connection,
):
    """A persistent 401 still surfaces as PorscheExceptionError(401).

    Connection.request() now makes one forced re-auth attempt on a 401 (the
    refresh succeeds here) before retrying; when the API keeps returning 401
    the error must ultimately propagate so the integration can trigger reauth.
    """
    with respx.mock(assert_all_called=False) as router:
        router.post(TOKEN_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "refreshed.access.token",
                    "refresh_token": "refreshed.refresh.token",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            ),
        )
        router.get(f"{API_BASE_URL}/connect/v1/vehicles").mock(
            return_value=httpx.Response(401, json={"error": "unauthorized"}),
        )

        account = PorscheConnectAccount(connection=authed_connection)
        with pytest.raises(PorscheExceptionError) as exc_info:
            await account.get_vehicles()
    assert exc_info.value.code == 401
    assert exc_info.value.message == "UNAUTHORIZED"


@pytest.mark.asyncio
async def test_account_creates_own_connection_when_none_passed():
    """If no Connection is provided, the account builds one from creds."""
    account = PorscheConnectAccount(username="u@x", password="pw")
    try:
        assert isinstance(account.connection, Connection)
        assert account.vehicles == []
    finally:
        await account.connection.close()


@pytest.mark.asyncio
async def test_after_sales_calls_carry_country_and_token(authed_connection: Connection):
    """Recalls, appointments and maintenance history go to the after-sales API with the same token."""
    recalls = [{"vin": "WP0ZZZY1ZZS000001", "campaigns": [{"id": "AMB1", "safetyRisk": True}], "campaignsCount": 1, "showingRecallEnabled": True}]
    with respx.mock(base_url=AFTERSALES_BASE_URL) as router:
        r_recalls = router.get("/recallreminder/fr/campaigns").mock(return_value=httpx.Response(200, json=recalls))
        router.get("/servicebooking/appointments").mock(return_value=httpx.Response(200, json={"appointments": []}))
        router.get("/service-history/fr/availabilities").mock(return_value=httpx.Response(200, json={"vehicles": [{"vin": "WP0ZZZY1ZZS000001"}]}))

        account = PorscheConnectAccount(connection=authed_connection)
        assert await account.get_recall_campaigns("FR", "fr") == recalls
        assert await account.get_service_appointments("fr") == []
        assert await account.get_maintenance_history_availability("FR") == [{"vin": "WP0ZZZY1ZZS000001"}]

    request = r_recalls.calls.last.request
    assert request.headers["x-country"] == "FR"
    # Required by the API, which answers 400 without it.
    assert request.headers["Accept-Language"] == "fr"
    assert request.headers["Authorization"] == "Bearer test.access.token"
    assert request.headers["X-Client-ID"]
