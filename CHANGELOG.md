# Changelog

## Unreleased

### Fixed

- Unlocking works for accounts whose PIN challenge is salted (`userChallenge`).
- A command whose immediate answer is not `PERFORMED` raises instead of passing
  for a success.
- A refresh token refused with 400 `invalid_grant` leads to a new login.
- An Auth0 screen that needs the user (MFA, consent, terms, e-mail) raises
  `PorscheAuthActionRequiredError` and the password is not sent again and again.
- A login error redirect stops before the credentials are sent; a throttled or
  captcha-blocked password step is no longer reported as a wrong password.
- Charging rate is read from `chargingRatekmPerMin`; the invented
  `chargingPower: 0` is gone.
- Climatisation counts as on while ventilating or holding; `connected` follows
  the latest overview.
- CLI: `-d` no longer prints session cookies, `~` works in `session_file`, a
  broken config no longer shows the password, an unknown VIN exits with an
  error, a session file is not reused for another account.

### Changed

- A PIN that is not made of digits is refused before anything is sent.
- `climatise_on()` keeps the seat zones the car reports instead of turning them off.
- The CLI session file defaults to `~/.porscheconnect.session`, and
  `session_file` is ignored in a `./.porscheconnect.cfg`.
- `vehicle.vehicle_closed` and `vehicle.tire_pressure_status` return `None`
  when the car reports nothing, for example in privacy mode, instead of `True`.
  Test with `is None` before `not`.
- A `Retry-After` above 30 seconds is no longer retried: the error is raised at
  once and carries the delay in `retry_after`.
- A command is polled every 15 seconds after the first 30 seconds of waiting.
- A refused login is not tried again for 30 seconds on the same `Connection`,
  unless a captcha code is given.
- `myporschecli unlock_vehicle` asks for the PIN when `--pin` is omitted.

### Fixed

- A failed status poll (5xx, 429, network) no longer reports an accepted
  command as failed, and the 240 second limit holds.
- A 429 or a 5xx during the login stops it before the password is sent.
- A request cancelled during a token refresh keeps the new refresh token.
- Unexpected payloads no longer raise raw Python errors.
- No duplicate vehicles after concurrent or forced `get_vehicles()`.
- A failed charging level change no longer alters the cached profiles.

### Security

- Debug logs leave out charging places, departure times and the name given to
  the car.
- The package is built in a job that has no right to publish it.

## 2.1.0

### Added

- **Hibernation mode**, "Interrupt communication" in My Porsche 22.26.51: the
  `HIBERNATION_MODE` measurement is requested, `vehicle.hibernation_mode`
  reads it, and `remote_services.hibernation_on()` / `hibernation_off()` send
  `HIBERNATION_MODE_START` / `HIBERNATION_MODE_STOP`. Command line:
  `hibernation_on`, `hibernation_off`.
- **AC charging current limit**: `vehicle.ac_charging_current_limit` (amperes,
  from `CHARGING_SETTINGS`) and
  `remote_services.set_ac_charging_current_limit(amperes)`, which sends
  `CHARGING_SETTINGS_AC_CURRENT_LIMIT_EDIT`; its capabilities metadata lists
  the values a car accepts. Command line: `ac_current_limit --amperes N`.
- **After-sales**, on `api.aftersales.porsche.com` with the same token:
  `account.get_recall_campaigns(country, language)` (open recall campaigns per
  vehicle), `account.get_service_appointments(country, language)` and
  `account.get_maintenance_history_availability(country, language)`. The API
  requires the language and writes its texts in it.
- `Connection.get()` and `Connection.request()` take extra `headers`, and a
  full `https://` URL for an API other than `API_BASE_URL`.

### Changed

- The requests carry the user agent of the current app (22.26.51, build
  200612). Porsche still accepts the previous one, 197861: this only keeps the
  library in line with the app.

## 2.0.0

### Changed

- **Published and imported as `pymyporscheconnect`** (was published as
  `pyporscheconnectapi-bartolije` and imported as `pyporscheconnectapi`, the
  import name of the original library). It can now be installed next to the
  original library, and next to its own 1.x, as Home Assistant needs while
  My Porsche Connect moves to its own domain. Replace
  `from pyporscheconnectapi.` by `from pymyporscheconnect.`; the logger is
  renamed the same way.
- **The command line tool is now `myporschecli`** (was `porschecli`, the name
  the original library and 1.x also install: pip would let one replace the
  other). Its options and commands do not change.

## 1.0.4

### Added

- Four measurements a Panamera G3 plug-in hybrid reports are requested, so
  `vehicle.data` holds them on cars that report them: `OTA_UPDATE_DETAILS`
  (state of the over-the-air software update), `OTA_CONSENT_STATUS`,
  `DIRECT_CHARGING` (`ENABLED_ON`, `ENABLED_OFF` or `HIDDEN`) and `TIMEZONE`.
  A car that doesn't support them simply leaves them out.

## 1.0.3

### Changed

- The requests carry the user agent of the current app (21.26.48, build
  197861). Porsche still refuses builds older than 183720 and accepts the
  previous one, 195601: this only keeps the library in line with the app.

## 1.0.2

### Changed

- The requests carry the user agent of the current app (21.26.46, build
  195601). Porsche refuses app builds older than 183720; the previous one,
  186611, was still accepted.
- A rejected token (401) is logged at debug level, not as a warning on every
  attempt.
- `porschecli token` shows the session (validity, scope) with the tokens
  masked. Since 1.0.0 it printed them in full; they stay in the session file.

### Fixed

- An undecodable body or too many redirects escaped as a raw `httpx`
  exception. Every error of the HTTP client is now a `PorscheExceptionError`.
- A command answered with `"status": null`, or with something that is not an
  object, raised `AttributeError`.

## 1.0.1

### Fixed

- `Connection.close()` closed an HTTP client the caller had passed in. It now
  only closes a client the connection created itself.
- An empty answer to a read (vehicle list, overview, pictures) raised
  `TypeError`. It is now a `PorscheExceptionError`, like every other failure.
- A login that Porsche refuses before the login page raised `KeyError('state')`.
  It is now a `PorscheExceptionError` with Porsche's reason.
- `unlock_vehicle` raised `AttributeError` on an empty answer to the PIN
  challenge.

### Changed

- Debug logs no longer hold the position of the car, its pairing codes or its
  full VIN in the payload dumps, and error messages name the request path
  without the list of measurements.

## 1.0.0

First stable release of this fork. One release for everything below.

### Breaking

- `rich` and `aiofiles` are no longer installed by default. Install
  `pyporscheconnectapi-bartolije[cli]` to use `porschecli`.
- A command the API answers with `ERROR` straight away raises
  `PorscheRemoteServiceError`, as an `ERROR` reached through polling already
  did. It used to return a status whose `state` was `ERROR`.
- `unlock_vehicle` raises `PorscheRemoteServiceError` when the car returns no
  PIN challenge or the PIN is malformed. It used to return `None` or raise
  `ValueError`.
- `PorscheVehicle.connected` returns `None`, not the string `"not available"`,
  when the API does not report it.
- `porschecli list` prints a list of vehicles instead of one merged dictionary;
  the unused `--profileactive` option is gone.
- `PorscheVehicle.vehicle_locked` returns `None`, not `False`, when the car
  does not report its lock state.
- `connection.log_request` (unused) is removed. `PorscheExceptionError` no
  longer accepts arbitrary keyword arguments.

### Fixed

- A command (lock, unlock, climatisation, charging, honk and flash) was sent
  again, up to three more times, after a 429, 502, 503, 504 or a network error,
  although the first one may have reached the car. Only reads are retried now.
- The debug log of an unlock held a hash a 4-digit PIN can be recovered from.
  It now only names the command.
- `main_battery_level` was always 0 for a plug-in hybrid.
- An enabled measurement with a `null` value raised `AttributeError` and failed
  the whole update.
- `porschecli token` printed `None`.
- `str()` of a `PorscheExceptionError` was empty; it is now the message.
- With an `httpx2` client, which Home Assistant 2026.11 and later pass to the
  library, HTTP errors, network failures and a rejected refresh token escaped as
  raw `httpx2` exceptions: no retry, no fresh login, no `PorscheExceptionError`.
  The library no longer depends on the exception classes of the client it is
  given, and accepts both `httpx.AsyncClient` and `httpx2.AsyncClient` in its
  annotations.
- A token endpoint answer that is not JSON, or has no `expires_in`, raised
  `JSONDecodeError` or `KeyError`.
- An empty or non-JSON API response raised a raw `JSONDecodeError`.
- A network failure during login raised a raw `httpx` exception.
- A used captcha code stayed on the client and broke the next full login.
- A measurement the API reports as disabled kept its last value forever.
- Incomplete payloads raised `KeyError` (`modelName`, `status`,
  `chargingProfile`, `isOpen`).
- `update_charging_profile` raised `KeyError` or `RuntimeError` without a
  profile list or an active profile.
- A token without a refresh token POSTed `None` to the token endpoint instead
  of logging in again.
- The `vin` argument of `PorscheVehicle` was ignored.
- CLI: the session file is written owner-only, and the token is saved when a
  command fails.

### Changed

- `has_porsche_connect` reads the `CONNECT_CONTRACT` measurement instead of
  always returning `True`. It is `False` only when the contract is reported
  disabled.
- Concurrent requests that hit a 401 refresh the token once.
- Command polling waits 1, 2, 3, 4 then 5 seconds between checks instead of
  1 second every time.
- Debug payloads are only serialised when the debug log is enabled.

### Added

- Type annotations throughout and a `py.typed` marker.
- `pyporscheconnectapi.__version__`.
- Packaging moved to `pyproject.toml`; the license metadata is
  `MIT AND Apache-2.0` and the Apache text ships as `LICENSE-APACHE`.
