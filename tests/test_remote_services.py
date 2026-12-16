"""Tests for pymyporscheconnect.remote_services.RemoteServices."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging

import httpx
import pytest
import respx

from pymyporscheconnect.connection import Connection
from pymyporscheconnect.const import API_BASE_URL
from pymyporscheconnect.exceptions import (
    PorscheExceptionError,
    PorscheRemoteServiceError,
)
from pymyporscheconnect.remote_services import ExecutionState
from pymyporscheconnect.vehicle import PorscheVehicle

VIN = "WP0ZZZTESTVIN0001"
STATUS_ID = "status-id-1"

# An ACCEPTED response triggers _block_until_done — which then polls
# /commands/{status_id} until it sees a terminal state.
ACCEPTED_RESPONSE = {
    "status": {"id": STATUS_ID, "result": "ACCEPTED"},
}
PERFORMED_STATUS = {
    "status": {"id": STATUS_ID, "result": "PERFORMED"},
}


@pytest.fixture
def api_routes():
    """respx router for the Porsche app API base URL."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        # _send_command trails with vehicle.get_stored_overview() —
        # provide a no-op-ish response so the GET doesn't blow up
        # _update_vehicle_data (which needs the full BASE_DATA set).
        router.get(url__regex=rf".*/connect/v1/vehicles/{VIN}\?.*").mock(
            return_value=httpx.Response(
                200,
                json={
                    "vin": VIN,
                    "modelName": "Taycan",
                    "modelType": {"engine": "BEV", "year": "2023"},
                    "systemInfo": {},
                    "timestamp": "2024-01-01T12:00:00Z",
                    "measurements": [],
                },
            ),
        )
        # _block_until_done polls /commands/{status_id} after ACCEPTED.
        router.get(f"/connect/v1/vehicles/{VIN}/commands/{STATUS_ID}").mock(
            return_value=httpx.Response(200, json=PERFORMED_STATUS),
        )
        yield router


def _make_vehicle(connection: Connection, **extra_data) -> PorscheVehicle:
    """Build a PorscheVehicle with the test VIN and any extra data."""
    data = {"vin": VIN, **extra_data}
    return PorscheVehicle(connection=connection, data=data)


async def _drain_polling_sleep(monkeypatch):
    """Make asyncio.sleep instant so PERFORMED tests don't pause 1s each."""
    real_sleep = asyncio.sleep

    async def _fast_sleep(seconds, *a, **kw):
        await real_sleep(0)

    monkeypatch.setattr("pymyporscheconnect.remote_services.asyncio.sleep", _fast_sleep)


# -- Happy paths -----------------------------------------------------------


@pytest.mark.asyncio
async def test_climatise_on_posts_remote_climatizer_start(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """`climatise_on()` POSTs key=REMOTE_CLIMATIZER_START with climate zones."""
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(authed_connection)
    status = await vehicle.remote_services.climatise_on(target_temperature=294.15)

    assert status.state == ExecutionState.PERFORMED
    body = json.loads(route.calls.last.request.content)
    assert body["key"] == "REMOTE_CLIMATIZER_START"
    assert body["payload"]["targetTemperature"] == 294.15
    assert body["payload"]["spin"] is None
    assert body["payload"]["climateZonesEnabled"] == {
        "frontLeft": False,
        "frontRight": False,
        "rearLeft": False,
        "rearRight": False,
    }


@pytest.mark.asyncio
async def test_climatise_off_posts_remote_climatizer_stop(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(authed_connection)
    status = await vehicle.remote_services.climatise_off()

    assert status.state == ExecutionState.PERFORMED
    body = json.loads(route.calls.last.request.content)
    assert body["key"] == "REMOTE_CLIMATIZER_STOP"
    assert body["payload"] == {}


@pytest.mark.parametrize(
    ("call", "key", "payload"),
    [
        (lambda rs: rs.hibernation_on(), "HIBERNATION_MODE_START", {}),
        (lambda rs: rs.hibernation_off(), "HIBERNATION_MODE_STOP", {}),
        (lambda rs: rs.set_ac_charging_current_limit(16), "CHARGING_SETTINGS_AC_CURRENT_LIMIT_EDIT", {"acChargingCurrentLimitA": 16, "spin": None}),
    ],
)
@pytest.mark.asyncio
async def test_hibernation_and_ac_current_limit_commands(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
    call,
    key,
    payload,
):
    """The commands carry the keys and payloads of the app (22.26.51)."""
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    status = await call(_make_vehicle(authed_connection).remote_services)

    assert status.state == ExecutionState.PERFORMED
    body = json.loads(route.calls.last.request.content)
    assert body == {"key": key, "payload": payload}


@pytest.mark.asyncio
async def test_lock_vehicle_posts_lock(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(authed_connection)
    status = await vehicle.remote_services.lock_vehicle()

    assert status.state == ExecutionState.PERFORMED
    body = json.loads(route.calls.last.request.content)
    assert body["key"] == "LOCK"


@pytest.mark.asyncio
async def test_unlock_vehicle_round_trips_challenge_then_unlock(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
    caplog,
):
    """unlock_vehicle posts SPIN_CHALLENGE, then UNLOCK with the hashed pin."""
    caplog.set_level(logging.DEBUG)
    await _drain_polling_sleep(monkeypatch)

    # The route fires twice — first for SPIN_CHALLENGE, then for UNLOCK.
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        side_effect=[
            httpx.Response(200, json={"data": {"challenge": "abcdef"}}),
            httpx.Response(200, json=ACCEPTED_RESPONSE),
        ],
    )

    vehicle = _make_vehicle(authed_connection)
    status = await vehicle.remote_services.unlock_vehicle(pin="1234")

    assert status.state == ExecutionState.PERFORMED
    assert route.call_count == 2

    challenge_body = json.loads(route.calls[0].request.content)
    unlock_body = json.loads(route.calls[1].request.content)

    assert challenge_body["key"] == "SPIN_CHALLENGE"
    assert unlock_body["key"] == "UNLOCK"
    spin = unlock_body["payload"]["spin"]
    assert spin["challenge"] == "abcdef"
    # SHA-512 of bytes.fromhex("1234abcdef") — 128 hex chars, uppercased.
    assert spin["hash"] == hashlib.sha512(bytes.fromhex("1234abcdef")).hexdigest().upper()
    assert spin["hash"] not in caplog.text


@pytest.mark.asyncio
async def test_unlock_vehicle_missing_pin_raises(
    authed_connection: Connection,
):
    """Calling unlock_vehicle() with no pin must raise — TypeError under the hood."""
    vehicle = _make_vehicle(authed_connection)
    with pytest.raises(TypeError):
        await vehicle.remote_services.unlock_vehicle()  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_flash_indicators_posts_honk_flash(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(authed_connection)
    await vehicle.remote_services.flash_indicators()

    body = json.loads(route.calls.last.request.content)
    assert body["key"] == "HONK_FLASH"
    assert body["payload"]["mode"] == "FLASH"


@pytest.mark.asyncio
async def test_honk_and_flash_indicators_posts_honk_and_flash(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(authed_connection)
    await vehicle.remote_services.honk_and_flash_indicators()

    body = json.loads(route.calls.last.request.content)
    assert body["key"] == "HONK_FLASH"
    assert body["payload"]["mode"] == "HONK_AND_FLASH"


# -- set_target_soc --------------------------------------------------------


@pytest.mark.asyncio
async def test_set_target_soc_uses_charging_settings_when_departures_set(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """If DEPARTURES is present in data, set_target_soc → CHARGING_SETTINGS_EDIT."""
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(authed_connection, DEPARTURES={"list": []})
    await vehicle.remote_services.set_target_soc(80)

    body = json.loads(route.calls.last.request.content)
    assert body["key"] == "CHARGING_SETTINGS_EDIT"
    assert body["payload"]["targetSoc"] == 80


@pytest.mark.asyncio
async def test_set_target_soc_clamps_low_and_high_values(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """update_charging_setting clamps targetSoc to [25, 100]."""
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(authed_connection, DEPARTURES={"list": []})
    await vehicle.remote_services.set_target_soc(5)
    body = json.loads(route.calls.last.request.content)
    assert body["payload"]["targetSoc"] == 25

    await vehicle.remote_services.set_target_soc(999)
    body = json.loads(route.calls.last.request.content)
    assert body["payload"]["targetSoc"] == 100


@pytest.mark.asyncio
async def test_set_target_soc_uses_charging_profiles_when_no_departures(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """If DEPARTURES is absent, set_target_soc → CHARGING_PROFILES_EDIT.

    Note: this exercises the path called out in known issue #319 (charging
    profiles). The current behavior mutates the active profile's minSoc and
    re-POSTs the whole list — we lock in *that* contract, not the eventual fix.
    """
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    vehicle = _make_vehicle(
        authed_connection,
        CHARGING_PROFILES={
            "list": [
                {"id": 1, "isEnabled": False, "minSoc": 40},
                {"id": 2, "isEnabled": True, "minSoc": 50},
            ],
        },
    )
    await vehicle.remote_services.set_target_soc(75)

    body = json.loads(route.calls.last.request.content)
    assert body["key"] == "CHARGING_PROFILES_EDIT"
    # The active profile (id=2) got its minSoc rewritten.
    active = next(p for p in body["payload"]["list"] if p["id"] == 2)
    assert active["minSoc"] == 75
    # The inactive profile is untouched.
    inactive = next(p for p in body["payload"]["list"] if p["id"] == 1)
    assert inactive["minSoc"] == 40


# -- Regressions -----------------------------------------------------------


@pytest.mark.asyncio
async def test_immediate_performed_response_yields_performed_state(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """When /commands returns a terminal PERFORMED with no status id, the
    returned RemoteServiceStatus must reflect PERFORMED, not UNKNOWN.

    Regression: prior to the fix, _send_command called
    `RemoteServiceStatus(result_code)` with a bare string, the constructor
    then ran `"status" in "PERFORMED"` (a string-in-string check) → False,
    `state` silently fell through to UNKNOWN. Callers had no way to tell a
    successful action from a server timeout.
    """
    await _drain_polling_sleep(monkeypatch)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(
            200,
            json={"status": {"result": "PERFORMED"}},
        ),
    )

    vehicle = _make_vehicle(authed_connection)
    status = await vehicle.remote_services.flash_indicators()
    assert status.state == ExecutionState.PERFORMED


@pytest.mark.asyncio
async def test_immediate_error_response_raises(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """An immediate ERROR result raises, like an ERROR reached through polling."""
    await _drain_polling_sleep(monkeypatch)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(
            200,
            json={"status": {"result": "ERROR"}},
        ),
    )

    vehicle = _make_vehicle(authed_connection)
    with pytest.raises(PorscheRemoteServiceError, match="ERROR"):
        await vehicle.remote_services.flash_indicators()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [{}, {"CHARGING_PROFILES": {"list": [{"id": 1, "isEnabled": False, "minSoc": 40}]}}],
)
async def test_update_charging_profile_without_usable_profile_raises(
    authed_connection: Connection,
    api_routes,
    data,
):
    """No profile list, or no active profile: a library error, not KeyError/RuntimeError."""
    vehicle = _make_vehicle(authed_connection, **data)
    with pytest.raises(PorscheRemoteServiceError, match="charging profile"):
        await vehicle.remote_services.update_charging_profile(minimum_charge_level=80)


@pytest.mark.asyncio
async def test_immediate_unknown_result_code_does_not_crash(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """A result code outside the ExecutionState enum (e.g. a future
    `REJECTED`) must not raise during RemoteServiceStatus construction —
    it falls back to UNKNOWN.
    """
    await _drain_polling_sleep(monkeypatch)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(
            200,
            json={"status": {"result": "REJECTED"}},
        ),
    )

    vehicle = _make_vehicle(authed_connection)
    status = await vehicle.remote_services.flash_indicators()
    assert status.state == ExecutionState.UNKNOWN
    # The original result code is still accessible via .status for debugging.
    assert status.status == "REJECTED"


# -- Failure paths ---------------------------------------------------------


@pytest.mark.asyncio
async def test_remote_service_raises_when_response_is_null(
    authed_connection: Connection,
    api_routes,
    monkeypatch,
):
    """A JSON-null response body from /commands → PorscheRemoteServiceError.

    `resp.json()` returns Python `None`, which the lib's `if response:` guard
    treats as a failure and raises PorscheRemoteServiceError.
    """
    await _drain_polling_sleep(monkeypatch)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, content=b"null"),
    )

    vehicle = _make_vehicle(authed_connection)
    with pytest.raises(PorscheRemoteServiceError):
        await vehicle.remote_services.flash_indicators()


@pytest.mark.asyncio
async def test_remote_service_propagates_http_error(
    authed_connection: Connection,
    api_routes,
):
    """A 500 from the API surfaces as PorscheExceptionError."""
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(500, json={"err": "boom"}),
    )

    vehicle = _make_vehicle(authed_connection)
    with pytest.raises(PorscheExceptionError) as exc_info:
        await vehicle.remote_services.flash_indicators()
    assert exc_info.value.code == 500


@pytest.mark.asyncio
async def test_send_command_succeeds_even_if_post_refresh_fails(
    authed_connection: Connection,
    monkeypatch,
):
    """A failing post-command status refresh must not mask command success."""
    await _drain_polling_sleep(monkeypatch)
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        router.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
            return_value=httpx.Response(200, json={"status": {"result": "PERFORMED"}}),
        )
        # Trailing get_stored_overview() blows up - must be swallowed.
        router.get(url__regex=rf".*/connect/v1/vehicles/{VIN}?.*").mock(
            return_value=httpx.Response(500, json={}),
        )

        vehicle = _make_vehicle(authed_connection)
        status = await vehicle.remote_services.flash_indicators()

    assert status.state == ExecutionState.PERFORMED


# -- Polling outcomes, PIN handling, enum fallbacks -------------------------


@pytest.mark.asyncio
async def test_polling_error_raises(authed_connection: Connection, api_routes, monkeypatch):
    await _drain_polling_sleep(monkeypatch)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )
    api_routes.get(f"/connect/v1/vehicles/{VIN}/commands/{STATUS_ID}").mock(
        return_value=httpx.Response(200, json={"status": {"id": STATUS_ID, "result": "ERROR"}}),
    )

    with pytest.raises(PorscheRemoteServiceError, match="failed"):
        await _make_vehicle(authed_connection).remote_services.lock_vehicle()


@pytest.mark.asyncio
async def test_polling_gives_up_after_the_timeout(authed_connection: Connection, api_routes, monkeypatch):
    """A command that never reaches a final state raises instead of polling forever."""
    await _drain_polling_sleep(monkeypatch)
    monkeypatch.setattr("pymyporscheconnect.remote_services._POLLING_TIMEOUT", 0.05)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )
    api_routes.get(f"/connect/v1/vehicles/{VIN}/commands/{STATUS_ID}").mock(
        return_value=httpx.Response(200, json={"status": {"id": STATUS_ID, "result": "IN_PROGRESS"}}),
    )

    with pytest.raises(PorscheRemoteServiceError, match="Did not receive remote service result"):
        await _make_vehicle(authed_connection).remote_services.lock_vehicle()


@pytest.mark.asyncio
async def test_polling_delay_grows_then_caps(authed_connection: Connection, api_routes, monkeypatch):
    slept: list[float] = []
    real_sleep = asyncio.sleep

    async def _record(seconds, *a, **kw):
        slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("pymyporscheconnect.remote_services.asyncio.sleep", _record)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )
    pending = httpx.Response(200, json={"status": {"id": STATUS_ID, "result": "IN_PROGRESS"}})
    api_routes.get(f"/connect/v1/vehicles/{VIN}/commands/{STATUS_ID}").mock(
        side_effect=[pending] * 6 + [httpx.Response(200, json=PERFORMED_STATUS)],
    )

    await _make_vehicle(authed_connection).remote_services.lock_vehicle()

    assert slept[:7] == [1, 2, 3, 4, 5, 5, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["direct_charge_on", "direct_charge_off"])
async def test_direct_charge_commands(authed_connection: Connection, api_routes, monkeypatch, command):
    await _drain_polling_sleep(monkeypatch)
    route = api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json=ACCEPTED_RESPONSE),
    )

    status = await getattr(_make_vehicle(authed_connection).remote_services, command)()

    assert status.state == ExecutionState.PERFORMED
    expected = "DIRECT_CHARGING_START" if command.endswith("on") else "DIRECT_CHARGING_STOP"
    assert json.loads(route.calls.last.request.content)["key"] == expected


@pytest.mark.asyncio
async def test_unlock_without_challenge_raises(authed_connection: Connection, api_routes):
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json={"data": {}}),
    )

    with pytest.raises(PorscheRemoteServiceError, match="no PIN challenge"):
        await _make_vehicle(authed_connection).remote_services.unlock_vehicle("1234")


@pytest.mark.asyncio
async def test_unlock_with_a_malformed_pin_does_not_echo_it(authed_connection: Connection, api_routes):
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(
        return_value=httpx.Response(200, json={"data": {"challenge": "abcdef"}}),
    )

    with pytest.raises(PorscheRemoteServiceError) as exc_info:
        await _make_vehicle(authed_connection).remote_services.unlock_vehicle("12zz")

    assert "12zz" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None


def test_execution_state_is_case_insensitive_and_falls_back():
    assert ExecutionState("performed") is ExecutionState.PERFORMED
    assert ExecutionState("REJECTED") is ExecutionState.UNKNOWN


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"status": None}, ["unexpected"]])
async def test_command_with_an_unusable_answer_is_a_library_error(authed_connection: Connection, api_routes, monkeypatch, body):
    await _drain_polling_sleep(monkeypatch)
    api_routes.post(f"/connect/v1/vehicles/{VIN}/commands").mock(return_value=httpx.Response(200, json=body))
    api_routes.get(url__regex=rf"/connect/v1/vehicles/{VIN}.*").mock(return_value=httpx.Response(200, json={"vin": VIN}))

    try:
        status = await _make_vehicle(authed_connection).remote_services.flash_indicators()
    except PorscheExceptionError:
        return
    assert status.state == ExecutionState.UNKNOWN
