"""Tests for pyporscheconnectapi_bartolije.connection.Connection."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
import respx

from pyporscheconnectapi_bartolije.connection import Connection
from pyporscheconnectapi_bartolije.const import (
    API_BASE_URL,
    AUTHORIZATION_SERVER,
    REDIRECT_URI,
    TOKEN_URL,
)
from pyporscheconnectapi_bartolije.exceptions import PorscheExceptionError

TOKEN_PAYLOAD = {
    "access_token": "fresh.access.token",
    "refresh_token": "fresh.refresh.token",
    "expires_in": 3600,
    "token_type": "Bearer",
}

REFRESHED_TOKEN_PAYLOAD = {
    "access_token": "refreshed.access.token",
    "refresh_token": "refreshed.refresh.token",
    "expires_in": 3600,
    "token_type": "Bearer",
}


def _redirect(location: str, status: int = 302) -> httpx.Response:
    return httpx.Response(status, headers={"Location": location})


@pytest.mark.asyncio
async def test_get_token_is_cached_across_calls(connection: Connection):
    """Once authenticated, subsequent get_token() calls return the same token
    without re-hitting the identity server.
    """
    with respx.mock(assert_all_called=False) as router:
        authorize_route = router.get(
            f"https://{AUTHORIZATION_SERVER}/authorize",
        ).mock(return_value=_redirect(f"{REDIRECT_URI}?code=AC&state=ST"))
        token_route = router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json=TOKEN_PAYLOAD),
        )

        first = await connection.get_token()
        second = await connection.get_token()

    assert first is second
    assert first["access_token"] == "fresh.access.token"
    # Only one trip through /authorize + /oauth/token.
    assert authorize_route.call_count == 1
    assert token_route.call_count == 1


@pytest.mark.asyncio
async def test_token_refresh_path_when_expired(email: str, password: str):
    """An expired token triggers a refresh, not a full re-login."""
    expired_token = {
        "access_token": "old.access.token",
        "refresh_token": "old.refresh.token",
        # Expired ~10 minutes ago, well past the 60s leeway.
        "expires_at": int(time.time()) - 600,
        "token_type": "Bearer",
    }

    async with httpx.AsyncClient() as client:
        conn = Connection(
            email=email,
            password=password,
            async_client=client,
            token=expired_token,
        )
        try:
            with respx.mock(assert_all_called=False) as router:
                authorize_route = router.get(
                    f"https://{AUTHORIZATION_SERVER}/authorize",
                )
                token_route = router.post(TOKEN_URL).mock(
                    return_value=httpx.Response(200, json=REFRESHED_TOKEN_PAYLOAD),
                )

                await conn.get_token()

            assert conn.token["access_token"] == "refreshed.access.token"
            # The refresh path uses /oauth/token only — /authorize must NOT be hit.
            assert authorize_route.call_count == 0
            assert token_route.call_count == 1
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_close_is_idempotent(email: str, password: str):
    """Calling Connection.close() twice doesn't raise."""
    conn = Connection(email=email, password=password)
    await conn.close()
    # Second close must not raise.
    await conn.close()
    assert conn.asyncClient.is_closed


@pytest.mark.asyncio
async def test_close_leaves_a_client_the_caller_passed_open(email: str, password: str):
    """Home Assistant shares its client: closing it would break the other users."""
    async with httpx.AsyncClient() as client:
        await Connection(email=email, password=password, async_client=client).close()
        assert not client.is_closed


@pytest.mark.asyncio
async def test_request_attaches_bearer_authorization_header(
    authed_connection: Connection,
):
    """Every API request carries `Authorization: Bearer <access_token>`."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        route = router.get("/connect/v1/vehicles").mock(
            return_value=httpx.Response(200, json=[]),
        )

        await authed_connection.get("/connect/v1/vehicles")

    auth_header = route.calls.last.request.headers.get("Authorization")
    assert auth_header == "Bearer test.access.token"


# -- Transient-error retry (issues #61 and #63) ----------------------------


@pytest.fixture
def _fast_retries(monkeypatch):
    """Make asyncio.sleep instant so retry-tests don't burn real seconds."""
    real_sleep = asyncio.sleep

    async def _instant(_seconds, *a, **kw):
        await real_sleep(0)

    monkeypatch.setattr("pyporscheconnectapi_bartolije.connection.asyncio.sleep", _instant)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_retries_on_504_then_succeeds(
    authed_connection: Connection,
):
    """A 504 Gateway Timeout should be retried, not propagated. Regression
    for upstream issue #61: polling for a remote service status timed out
    and bubbled up as PorscheExceptionError, marking every entity
    Unavailable in HA.
    """
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        route = router.get("/connect/v1/vehicles/V/commands/X").mock(
            side_effect=[
                httpx.Response(504, json={}),
                httpx.Response(504, json={}),
                httpx.Response(200, json={"status": {"result": "PERFORMED"}}),
            ],
        )

        result = await authed_connection.get("/connect/v1/vehicles/V/commands/X")

    assert result == {"status": {"result": "PERFORMED"}}
    assert route.call_count == 3


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_retries_on_429_then_succeeds(
    authed_connection: Connection,
):
    """A 429 Too Many Requests should be retried. Regression for upstream
    issue #63: every Porsche Connect entity went Unavailable until HA was
    restarted manually.
    """
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        route = router.get("/connect/v1/vehicles/V").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "1"}),
                httpx.Response(200, json={"vin": "V"}),
            ],
        )

        result = await authed_connection.get("/connect/v1/vehicles/V")

    assert result == {"vin": "V"}
    assert route.call_count == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_does_not_retry_on_400(
    authed_connection: Connection,
):
    """A 400 Bad Request is a client error — raise immediately, don't retry."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        route = router.get("/connect/v1/vehicles/V").mock(
            return_value=httpx.Response(400, json={}),
        )

        with pytest.raises(PorscheExceptionError) as exc_info:
            await authed_connection.get("/connect/v1/vehicles/V")

    assert exc_info.value.code == 400
    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_gives_up_after_max_retries(
    authed_connection: Connection,
):
    """If the server keeps returning 504, eventually raise PorscheExceptionError."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        route = router.get("/connect/v1/vehicles/V").mock(
            return_value=httpx.Response(504, json={}),
        )

        with pytest.raises(PorscheExceptionError) as exc_info:
            await authed_connection.get("/connect/v1/vehicles/V")

    assert exc_info.value.code == 504
    # 1 initial attempt + 3 retries = 4 calls.
    assert route.call_count == 4


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_retries_on_transport_error_then_succeeds(
    authed_connection: Connection,
):
    """A transport error (e.g. connection reset) is retried, then succeeds."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        route = router.get("/connect/v1/vehicles/V").mock(
            side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json={"vin": "V"})],
        )

        result = await authed_connection.get("/connect/v1/vehicles/V")

    assert result == {"vin": "V"}
    assert route.call_count == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_wraps_persistent_transport_error(
    authed_connection: Connection,
):
    """A persistent transport error is wrapped in PorscheExceptionError after retries."""
    with respx.mock(base_url=API_BASE_URL, assert_all_called=False) as router:
        route = router.get("/connect/v1/vehicles/V").mock(
            side_effect=httpx.ConnectError("down"),
        )

        with pytest.raises(PorscheExceptionError):
            await authed_connection.get("/connect/v1/vehicles/V")

    assert route.call_count == 4


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_reauths_once_on_401_then_succeeds(
    authed_connection: Connection,
):
    """A 401 forces a single token refresh then retries the request successfully."""
    with respx.mock(assert_all_called=False) as router:
        token_route = router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json=REFRESHED_TOKEN_PAYLOAD),
        )
        api_route = router.get(f"{API_BASE_URL}/connect/v1/vehicles/V").mock(
            side_effect=[httpx.Response(401, json={}), httpx.Response(200, json={"vin": "V"})],
        )

        result = await authed_connection.get("/connect/v1/vehicles/V")

    assert result == {"vin": "V"}
    assert token_route.call_count == 1
    assert api_route.call_count == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("_fast_retries")
async def test_request_raises_after_second_401(
    authed_connection: Connection,
):
    """If a 401 persists after the forced refresh, raise PorscheExceptionError(401)."""
    with respx.mock(assert_all_called=False) as router:
        router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json=REFRESHED_TOKEN_PAYLOAD),
        )
        api_route = router.get(f"{API_BASE_URL}/connect/v1/vehicles/V").mock(
            return_value=httpx.Response(401, json={}),
        )

        with pytest.raises(PorscheExceptionError) as exc_info:
            await authed_connection.get("/connect/v1/vehicles/V")

    assert exc_info.value.code == 401
    assert api_route.call_count == 2


@pytest.mark.asyncio
async def test_request_empty_body_returns_none(authed_connection: Connection):
    with respx.mock() as router:
        router.delete(f"{API_BASE_URL}/x").mock(return_value=httpx.Response(204))
        assert await authed_connection.delete("/x") is None


@pytest.mark.asyncio
async def test_request_wraps_non_json_body(authed_connection: Connection):
    """An HTML maintenance page served with a 200 is a library error, not JSONDecodeError."""
    with respx.mock() as router:
        router.get(f"{API_BASE_URL}/x").mock(return_value=httpx.Response(200, text="<html>maintenance</html>"))
        with pytest.raises(PorscheExceptionError, match="Non-JSON response"):
            await authed_connection.get("/x")


@pytest.mark.asyncio
async def test_concurrent_401s_refresh_the_token_once(authed_connection: Connection):
    def api(request: httpx.Request) -> httpx.Response:
        fresh = request.headers["Authorization"] == "Bearer refreshed.access.token"
        return httpx.Response(200 if fresh else 401, json={})

    with respx.mock() as router:
        token_route = router.post(TOKEN_URL).mock(
            return_value=httpx.Response(200, json=REFRESHED_TOKEN_PAYLOAD),
        )
        router.get(f"{API_BASE_URL}/x").mock(side_effect=api)

        await asyncio.gather(*(authed_connection.get("/x") for _ in range(3)))

    assert token_route.call_count == 1


def test_exception_str_carries_the_message():
    """Callers (Home Assistant) format the exception straight into the UI."""
    assert str(PorscheExceptionError(503)) == "SERVICE_MAINTENANCE"
    assert str(PorscheExceptionError("boom")) == "boom"
    assert str(PorscheExceptionError(403, response_body="denied")) == "UNKNOWN_ERROR_403: denied"


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (400, "BAD_REQUEST"),
        (401, "UNAUTHORIZED"),
        (404, "NOT_FOUND"),
        (405, "MOBILE_ACCESS_DISABLED"),
        (408, "VEHICLE_UNAVAILABLE"),
        (423, "ACCOUNT_LOCKED"),
        (429, "TOO_MANY_REQUESTS"),
        (500, "SERVER_ERROR"),
        (504, "UPSTREAM_TIMEOUT"),
        (418, "UNKNOWN_ERROR_418"),
    ],
)
def test_exception_message_per_http_code(code, message):
    exc = PorscheExceptionError(code)
    assert (exc.code, str(exc)) == (code, message)


@pytest.mark.asyncio
async def test_put_sends_a_put(authed_connection: Connection):
    with respx.mock() as router:
        route = router.put(f"{API_BASE_URL}/x").mock(return_value=httpx.Response(200, json={"ok": True}))
        assert await authed_connection.put("/x", json={"a": 1}) == {"ok": True}
    assert route.called


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.Response(504), httpx.ReadTimeout("slow")])
async def test_command_is_not_sent_again_after_a_transient_failure(authed_connection: Connection, failure):
    """A 504 or a timeout does not say the command was lost: sending it again could run it twice."""
    with respx.mock(base_url=API_BASE_URL) as router:
        route = router.post("/connect/v1/vehicles/VIN/commands").mock(side_effect=[failure, httpx.Response(200, json={})])

        with pytest.raises(PorscheExceptionError):
            await authed_connection.post("/connect/v1/vehicles/VIN/commands", json={"key": "HONK_FLASH"})

    assert route.call_count == 1


@pytest.mark.asyncio
async def test_empty_answer_to_a_read_is_a_library_error(authed_connection: Connection):
    with respx.mock(base_url=API_BASE_URL) as router:
        router.get("/connect/v1/vehicles").mock(return_value=httpx.Response(204))

        with pytest.raises(PorscheExceptionError, match="Empty response on /connect/v1/vehicles"):
            await authed_connection.get("/connect/v1/vehicles?mf=A&mf=B")


@pytest.mark.asyncio
async def test_login_refused_before_the_login_page_gives_the_reason(connection: Connection):
    with respx.mock(assert_all_called=False) as router:
        router.get(f"https://{AUTHORIZATION_SERVER}/authorize").mock(
            return_value=_redirect(f"{REDIRECT_URI}?error=unauthorized_client&error_description=Callback+URL+mismatch"),
        )

        with pytest.raises(PorscheExceptionError, match="Callback URL mismatch"):
            await connection.get_token()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [httpx.DecodingError("bad body"), httpx.TooManyRedirects("loop")])
async def test_any_http_client_error_is_a_library_error(authed_connection: Connection, failure):
    with respx.mock(base_url=API_BASE_URL) as router:
        router.post("/connect/v1/vehicles/VIN/commands").mock(side_effect=failure)

        with pytest.raises(PorscheExceptionError):
            await authed_connection.post("/connect/v1/vehicles/VIN/commands", json={})
