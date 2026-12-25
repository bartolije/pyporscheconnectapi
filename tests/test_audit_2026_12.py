"""Partial failures and missing data: one test per fix of the December 2026 audit."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from pymyporscheconnect import remote_services
from pymyporscheconnect.account import PorscheConnectAccount
from pymyporscheconnect.connection import Connection
from pymyporscheconnect.exceptions import (
    PorscheExceptionError,
    PorscheLoginThrottledError,
    PorscheRemoteServiceError,
    PorscheWrongCredentialsError,
)
from pymyporscheconnect.remote_services import ExecutionState
from pymyporscheconnect.vehicle import PorscheVehicle, _for_log

ACCEPTED = {"status": {"id": "s", "result": "ACCEPTED"}}
PERFORMED = {"status": {"id": "s", "result": "PERFORMED"}}


@pytest.fixture
def slept(monkeypatch) -> list[float]:
    """Make every sleep instant and record the delays."""
    delays: list[float] = []
    real_sleep = asyncio.sleep

    async def _fast(seconds, *a, **kw):
        delays.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _fast)
    return delays


def _connection(handler, expires_at: float = 4_000_000_000, **token) -> Connection:
    token = token or {"access_token": "A", "refresh_token": "R1", "expires_at": expires_at}
    return Connection("a@b.c", "pw", async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), token=token)


def _car(handler, **data) -> PorscheVehicle:
    return PorscheVehicle(_connection(handler), vin="VIN1", data=data)


def _login(seen: list[str], identifier: int = 200, password: int = 400):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/authorize":
            return httpx.Response(302, headers={"location": "/u/login/identifier?state=S"})
        if request.url.path == "/u/login/identifier":
            return httpx.Response(identifier, headers={"retry-after": "600"})
        return httpx.Response(password, text="<div role=alert>Wrong password</div>")

    return handler


def test_nothing_reported_is_unknown_not_closed():
    car = PorscheVehicle(None, vin="VIN1", data={"TIRE_PRESSURE": []})
    assert car.vehicle_closed is None
    assert car.tire_pressure_status is None


def test_debug_log_hides_places_and_names():
    dump = _for_log(
        {
            "customName": "Titine",
            "measurements": [
                {"key": "CHARGING_PROFILES", "value": {"list": [{"name": "Maison"}]}},
                {"key": "CHARGING_SUMMARY", "value": {"chargingProfile": {"position": {"latitude": 48.85}}}},
            ],
        },
        "VIN1",
    )
    assert not any(secret in dump for secret in ("Titine", "Maison", "48.85"))


async def test_profile_position_is_not_logged(slept, caplog):
    profile = {"id": 1, "isEnabled": True, "minSoc": 30, "position": {"latitude": 48.85}}
    car = _car(lambda _r: httpx.Response(500), CHARGING_PROFILES={"list": [profile]})

    with caplog.at_level(logging.DEBUG, "pymyporscheconnect"), pytest.raises(PorscheExceptionError):
        await car.remote_services.set_target_soc(90)

    assert "48.85" not in caplog.text
    # And the cached profile keeps its level: the command failed.
    assert car.data["CHARGING_PROFILES"]["list"][0]["minSoc"] == 30


@pytest.mark.parametrize("failure", [500, 429, 503, "network", "html"])
async def test_a_failed_poll_does_not_fail_an_accepted_command(slept, failure):
    polls = []

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json=ACCEPTED)
        if "/commands/" not in request.url.path:
            return httpx.Response(200, json={})
        polls.append(1)
        # Enough to outlast the retries of a single GET.
        if len(polls) <= 4:
            if failure == "network":
                msg = "down"
                raise httpx.ConnectError(msg, request=request)
            return httpx.Response(200, text="<html>") if failure == "html" else httpx.Response(failure)
        return httpx.Response(200, json=PERFORMED)

    status = await _car(handler).remote_services.lock_vehicle()

    assert status.state == ExecutionState.PERFORMED


async def test_the_deadline_holds_against_a_hanging_poll(monkeypatch):
    monkeypatch.setattr(remote_services, "_POLLING_DELAY", 0.01)
    monkeypatch.setattr(remote_services, "_POLLING_TIMEOUT", 0.1)

    async def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json=ACCEPTED)
        await asyncio.sleep(30)
        return httpx.Response(200, json=PERFORMED)

    async with asyncio.timeout(5):
        with pytest.raises(PorscheRemoteServiceError, match="Did not receive"):
            await _car(handler).remote_services.lock_vehicle()


async def test_polling_slows_down_and_stays_quiet(slept, caplog):
    pending = [{"status": {"id": "s", "result": "IN_PROGRESS"}}] * 10

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json=ACCEPTED)
        if "/commands/" not in request.url.path:
            return httpx.Response(200, json={})
        return httpx.Response(200, json=pending.pop() if pending else PERFORMED)

    await _car(handler).remote_services.lock_vehicle()

    assert slept[:10] == [1, 2, 3, 4, 5, 5, 5, 5, 15, 15]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    ("identifier", "password", "error", "steps"),
    [
        (429, 302, PorscheLoginThrottledError, 2),
        (502, 302, PorscheExceptionError, 2),
        (200, 429, PorscheLoginThrottledError, 3),
    ],
)
async def test_an_unavailable_auth0_stops_the_login(identifier, password, error, steps):
    seen: list[str] = []

    with pytest.raises(error):
        await _connection(_login(seen, identifier, password), x="y").get_token()

    assert len(seen) == steps


async def test_queued_requests_send_a_wrong_password_once():
    seen: list[str] = []
    connection = _connection(_login(seen), x="y")

    results = await asyncio.gather(*[connection.get("/x") for _ in range(5)], return_exceptions=True)

    assert all(isinstance(r, PorscheWrongCredentialsError) for r in results)
    assert seen.count("/u/login/password") == 1


async def test_a_long_retry_after_is_passed_on_without_retrying(slept):
    seen = []

    def handler(request):
        seen.append(1)
        return httpx.Response(429, headers={"retry-after": "600"})

    with pytest.raises(PorscheExceptionError) as error:
        await _connection(handler).get("/x")

    assert (len(seen), slept, error.value.retry_after) == (1, [], 600)


@pytest.mark.parametrize(
    "payload",
    [
        {"measurements": None},
        {"measurements": ["?"]},
        {"measurements": [{"key": "CHARGING_RATE", "status": {"isEnabled": True}, "value": 1}]},
        {"measurements": [{"key": "CHARGING_SUMMARY", "status": {"isEnabled": True}, "value": {"targetDateTimeWithOffset": "n/a"}}]},
        {"modelType": None, "measurements": [{"key": "GPS_LOCATION", "status": {"isEnabled": True}, "value": {"location": "1,2,3"}}]},
    ],
)
async def test_unexpected_payloads_do_not_raise(payload):
    car = _car(lambda _r: httpx.Response(200, json={"vin": "VIN1", **payload}))

    await car.get_stored_overview()

    assert car.location == (None, None, None)
    assert car.has_electric_drivetrain is False
    assert repr(car)


async def test_pictures_and_null_status_do_not_raise(slept):
    car = _car(lambda _r: httpx.Response(200, json=[{"view": "a"}, {"view": "b", "url": "u"}]))
    await car.get_picture_locations()
    assert car.picture_locations == {"b": "u"}

    def handler(request):
        if request.method == "POST":
            return httpx.Response(200, json=ACCEPTED)
        if "/commands/" not in request.url.path:
            return httpx.Response(200, json={})
        return httpx.Response(200, json=polls.pop(0))

    polls = [{"status": None}, PERFORMED]
    assert (await _car(handler).remote_services.lock_vehicle()).state == ExecutionState.PERFORMED


async def test_a_cancelled_refresh_keeps_the_rotated_token():
    started = asyncio.Event()

    async def handler(_request):
        started.set()
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"access_token": "B", "refresh_token": "R2", "expires_in": 3600})

    connection = _connection(handler, expires_at=1)
    task = asyncio.create_task(connection.get_token())
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert connection.token.refresh_token == "R2"


@pytest.mark.parametrize("concurrent", [True, False])
async def test_vehicles_are_listed_once(concurrent):
    account = PorscheConnectAccount(connection=_connection(lambda _r: httpx.Response(200, json=[{"vin": "VIN1"}])))

    if concurrent:
        await asyncio.gather(account.get_vehicles(), account.get_vehicles())
    else:
        await account.get_vehicles()
        await account.get_vehicles(force_init=True)

    assert [v.vin for v in account.vehicles] == ["VIN1"]
