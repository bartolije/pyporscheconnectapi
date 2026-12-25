"""Second round of the December 2026 audit: login screens, PIN, command results, CLI files."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from pymyporscheconnect import cli
from pymyporscheconnect.connection import Connection
from pymyporscheconnect.exceptions import (
    PorscheAuthActionRequiredError,
    PorscheExceptionError,
    PorscheLoginThrottledError,
    PorscheRemoteServiceError,
)
from pymyporscheconnect.remote_services import _pin_hash
from pymyporscheconnect.vehicle import PorscheVehicle

ACCEPTED_WITHOUT_ID = {"status": {"result": "ACCEPTED"}}
CODE = "my-porsche-app://auth0/callback?code=C"


def _connection(handler, **token) -> Connection:
    return Connection("a@b.c", "pw", async_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), token=token or None)


def _auth0(seen: list[str], *, authorize=None, password=None, resume=None):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append(path)
        if path == "/authorize":
            return authorize or httpx.Response(302, headers={"location": "/u/login/identifier?state=S"})
        if path == "/u/login/identifier":
            return httpx.Response(200)
        if path == "/u/login/password":
            return password or httpx.Response(302, headers={"location": "/authorize/resume?state=S"})
        if path == "/authorize/resume":
            return resume or httpx.Response(302, headers={"location": CODE})
        return httpx.Response(200)

    return handler


@pytest.mark.parametrize("screen", ["/u/mfa-email-challenge", "/u/consent?state=S", "/u/accept-terms"])
async def test_a_screen_for_the_user_stops_the_login(screen):
    seen: list[str] = []
    connection = _connection(_auth0(seen, resume=httpx.Response(302, headers={"location": screen})))

    for _ in range(2):
        with pytest.raises(PorscheAuthActionRequiredError):
            await connection.get_token()

    assert seen.count("/u/login/password") == 1
    assert seen.count("/authorize/resume") == 1


async def test_an_error_redirect_stops_before_the_credentials():
    seen: list[str] = []
    location = "my-porsche-app://auth0/callback?error=invalid_request&state=S"
    connection = _connection(_auth0(seen, authorize=httpx.Response(302, headers={"location": location})))

    with pytest.raises(PorscheExceptionError):
        await connection.get_token()

    assert seen == ["/authorize"]


async def test_throttled_resume_is_not_polled_again():
    seen: list[str] = []
    connection = _connection(_auth0(seen, resume=httpx.Response(429)))

    with pytest.raises(PorscheLoginThrottledError):
        await connection.get_token()

    assert seen.count("/authorize/resume") == 1


async def test_block_message_of_the_new_pages_is_not_a_wrong_password():
    context = base64.b64encode(json.dumps({"transaction": {"errors": [{"code": "too_many_attempts"}]}}).encode()).decode()
    page = httpx.Response(400, text=f'<script>atob("{context}")</script>')

    with pytest.raises(PorscheLoginThrottledError):
        await _connection(_auth0([], password=page)).get_token()


async def test_invalid_grant_leads_to_a_new_login():
    def handler(request: httpx.Request) -> httpx.Response:
        if b"grant_type=refresh_token" in request.content:
            return httpx.Response(400, json={"error": "invalid_grant"})
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "NEW", "expires_in": 3600})
        return httpx.Response(302, headers={"location": CODE})

    token = await _connection(handler, access_token="A", refresh_token="R", expires_at=1).get_token()

    assert token["access_token"] == "NEW"


def test_pin_hash_salted_and_plain():
    # Expected values computed with `openssl kdf PBKDF2` and `shasum -a 512`.
    assert _pin_hash("1234", "cafebabe", "0a0b0c0d") == (
        "65D1E8DD54B14BF29D13D00D2F599ABC7B82DBD34558B792FE651285AE0121D35989FA6D50E0A08A98ADCA9E9E253E878E2EE4E5213CE8C66CD341985A3695F0"
    )
    assert _pin_hash("1234", "cafebabe", None) != _pin_hash("1234", "cafebabe", "0a0b0c0d")


@pytest.mark.parametrize("pin", ["", "abcd", "12 34"])
async def test_a_malformed_pin_sends_nothing(pin):
    seen: list[str] = []
    vehicle = PorscheVehicle(_connection(_auth0(seen), access_token="A", expires_at=4_000_000_000), vin="VIN1", data={})

    with pytest.raises(PorscheRemoteServiceError):
        await vehicle.remote_services.unlock_vehicle(pin)

    assert seen == []


async def test_accepted_without_an_id_is_not_a_success():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=ACCEPTED_WITHOUT_ID)

    vehicle = PorscheVehicle(_connection(handler, access_token="A", expires_at=4_000_000_000), vin="VIN1", data={})

    with pytest.raises(PorscheRemoteServiceError):
        await vehicle.remote_services.lock_vehicle()


async def test_cli_ignores_a_session_of_another_account(tmp_path):
    session = tmp_path / "session"
    victim = tmp_path / "victim"
    victim.write_text("keep")
    session.symlink_to(victim)

    await cli.save_token(session, {"access_token": "A", "account": "a@b.c"})

    assert victim.read_text() == "keep"
    assert not session.is_symlink()
    assert session.stat().st_mode & 0o777 == 0o600
