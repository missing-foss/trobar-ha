# SPDX-FileCopyrightText: 2026 missing-foss
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Tests for the coordinator's auth-failure handling (trobar-ha#28).

trobar-server#478 started revoking non-admin-minted integration tokens
on upgrade, which makes a 401 mid-poll a real, reachable case rather
than a theoretical one. Before this, a 401 fell into the same
UpdateFailed bucket as a rate limit or a network blip -- retried
forever, with no way for Home Assistant to ever prompt for a new token.
"""

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import CONF_API_TOKEN, CONF_URL
from homeassistant.helpers import update_coordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trobar import coordinator
from custom_components.trobar.const import DOMAIN

DEVICES_URL = "http://trobar.local/api/integrations/devices"
SERVER_URL = "http://trobar.local/api/integrations/server"
SAMPLE_SERVER_STATUS = {
    "version": "2.9.0",
    "track_count": 100,
    "total_bytes": 5_000_000_000,
    "scan_running": False,
    "last_scan_at": None,
}


def _entry(hass) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="http://trobar.local",
        data={CONF_URL: "http://trobar.local", CONF_API_TOKEN: "abc123"},
    )
    entry.add_to_hass(hass)
    return entry


def _reauth_flow_pending(hass, entry_id: str) -> bool:
    return any(
        flow["context"].get("source") == SOURCE_REAUTH
        and flow["context"].get("entry_id") == entry_id
        for flow in hass.config_entries.flow.async_progress()
    )


async def test_a_401_on_first_setup_starts_a_reauth_flow(hass, aioclient_mock):
    aioclient_mock.get(DEVICES_URL, status=401)
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert _reauth_flow_pending(hass, entry.entry_id)


async def test_a_401_after_a_successful_setup_starts_a_reauth_flow(
    hass, aioclient_mock
):
    # Distinct code path from the one above: first-refresh-during-setup
    # propagates ConfigEntryAuthFailed up to config entry setup, which
    # starts reauth; a later scheduled refresh has the coordinator start
    # it directly (see update_coordinator.py's own two call sites this
    # integration relies on). Both must work.
    aioclient_mock.get(DEVICES_URL, json=[])
    aioclient_mock.get(SERVER_URL, json=SAMPLE_SERVER_STATUS)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not _reauth_flow_pending(hass, entry.entry_id)

    aioclient_mock.clear_requests()
    aioclient_mock.get(DEVICES_URL, status=401)
    await entry.runtime_data.devices.async_refresh()
    await hass.async_block_till_done()

    assert _reauth_flow_pending(hass, entry.entry_id)


async def test_a_429_does_not_start_a_reauth_flow(hass, aioclient_mock):
    # The control case trobar-ha#28 explicitly calls out: rate-limiting
    # produces failures too, and must stay in the retry-forever
    # UpdateFailed path, not prompt the user to re-enter a perfectly
    # good token.
    aioclient_mock.get(DEVICES_URL, status=429)
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert not _reauth_flow_pending(hass, entry.entry_id)


async def test_a_connection_error_does_not_start_a_reauth_flow(hass, aioclient_mock):
    aioclient_mock.get(DEVICES_URL, status=500)
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert not _reauth_flow_pending(hass, entry.entry_id)


class _StandInUnreachable(UpdateFailed):
    """Home Assistant 2026.12's UpdateFailedUnreachable, on any core: the
    pinned and floor cores predate it, where the real name is UpdateFailed
    itself and a test couldn't tell the two apart."""


async def _set_up_then_fail(hass, aioclient_mock, monkeypatch, **failure):
    monkeypatch.setattr(coordinator, "UpdateFailedUnreachable", _StandInUnreachable)
    aioclient_mock.get(DEVICES_URL, json=[])
    aioclient_mock.get(SERVER_URL, json=SAMPLE_SERVER_STATUS)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    aioclient_mock.clear_requests()
    aioclient_mock.get(DEVICES_URL, **failure)
    devices = entry.runtime_data.devices
    await devices.async_refresh()
    await hass.async_block_till_done()
    assert not devices.last_update_success
    return devices.last_exception


@pytest.mark.parametrize(
    "failure",
    [
        {"exc": aiohttp.ClientConnectionError()},
        {"exc": aiohttp.ClientConnectorError(None, OSError(111, "refused"))},
        {"exc": TimeoutError()},
    ],
    ids=["connection", "refused", "timeout"],
)
async def test_a_server_that_cannot_be_reached_is_unreachable(
    hass, aioclient_mock, monkeypatch, failure
):
    err = await _set_up_then_fail(hass, aioclient_mock, monkeypatch, **failure)
    assert type(err) is _StandInUnreachable
    assert str(err) == "Could not reach the server"


@pytest.mark.parametrize(
    "failure",
    [{"status": 500}, {"status": 502}, {"status": 429}],
    ids=["500", "502", "429"],
)
async def test_a_server_that_answers_with_an_error_is_not_unreachable(
    hass, aioclient_mock, monkeypatch, failure
):
    err = await _set_up_then_fail(hass, aioclient_mock, monkeypatch, **failure)
    assert type(err) is UpdateFailed


def test_the_unreachable_class_is_the_cores_own_or_updatefailed():
    # 2026.12 and later: Home Assistant's class. Before: UpdateFailed, so
    # the integration loads and logs as it did.
    assert coordinator.UpdateFailedUnreachable is getattr(
        update_coordinator, "UpdateFailedUnreachable", UpdateFailed
    )
