"""Tests for the active Tuya LAN rediscovery sweeper."""

import logging
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_local import discovery
from custom_components.tuya_local.const import (
    CONF_DEVICE_CID,
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_POLL_ONLY,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DATA_DISCOVERY,
    DOMAIN,
)
from custom_components.tuya_local.discovery import (
    TuyaLANRediscovery,
    async_start_discovery,
    async_stop_discovery,
)

TESTKEY = ")<jO<@)'P1|kR$Kd"
DEVID = "bf1234567890abcdef"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _make_entry(
    hass, host="192.168.1.10", options=None, state=ConfigEntryState.LOADED, **data
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=13,
        state=state,
        minor_version=20,
        title="thermostat",
        data={
            CONF_DEVICE_ID: DEVID,
            CONF_HOST: host,
            CONF_LOCAL_KEY: TESTKEY,
            CONF_POLL_ONLY: False,
            CONF_PROTOCOL_VERSION: "auto",
            CONF_TYPE: "polytherm_polyalpha_thermostat",
            **data,
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


def _set_device(hass, returned_state, device_id=DEVID):
    """Register a fake device object in hass.data under the device id."""
    device = type("Dev", (), {"has_returned_state": returned_state})()
    hass.data.setdefault(DOMAIN, {})[device_id] = {"device": device}
    return device


def _scan_result(gwid=DEVID, product="keyabc123", ip="192.168.1.10", **extra):
    """A tinytuya.deviceScan-style result: keyed by IP, carrying gwId/productKey."""
    info = {"gwId": gwid, "ip": ip, "version": "3.5", **extra}
    if product is not None:
        info["productKey"] = product
    return {ip: info}


def _patch_flow_init(hass, mocker):
    """Patch the config-entries flow init with an awaitable mock."""
    return mocker.patch.object(
        hass.config_entries.flow, "async_init", new_callable=AsyncMock
    )


@pytest.fixture
def local_network(mocker):
    """Expose a LAN that crosses a /24 boundary."""
    mocker.patch.object(
        discovery,
        "async_get_adapters",
        return_value=[{"ipv4": [{"address": "192.168.1.2", "network_prefix": 23}]}],
    )


@pytest.fixture
def probe(mocker, local_network):
    """Simulate valid status on the local network."""
    client = mocker.patch.object(discovery.tinytuya, "Device")
    client.return_value.status.return_value = {"dps": {"1": False}}
    return client


@pytest.fixture
def scan(mocker):
    return mocker.patch.object(
        discovery, "_scan_all", return_value=_scan_result(ip="192.168.1.55")
    )


@pytest.mark.asyncio
async def test_sweep_updates_unreachable_changed_host(hass, caplog, scan, probe):
    """Verify with the entry's key and update both locations in one operation."""
    entry = _make_entry(hass, host="10.0.0.1", options={CONF_HOST: "192.168.1.103"})
    _set_device(hass, returned_state=False)
    listener = AsyncMock()
    entry.add_update_listener(listener)
    with caplog.at_level(logging.WARNING, logger=discovery.__name__):
        await TuyaLANRediscovery(hass)._async_sweep()
        await hass.async_block_till_done()

    assert entry.data[CONF_HOST] == entry.options[CONF_HOST] == "192.168.1.55"
    probe.assert_called_once_with(
        DEVID,
        "192.168.1.55",
        TESTKEY,
        version=3.5,
        connection_timeout=3,
        connection_retry_limit=1,
        send_retry_limit=0,
    )
    probe.return_value.status.assert_called_once_with()
    probe.return_value.close.assert_called_once_with()
    listener.assert_awaited_once_with(hass, entry)
    assert "192.168.1.55" in caplog.text
    assert "192.168.1.103" in caplog.text
    assert TESTKEY not in caplog.text


@pytest.mark.asyncio
async def test_repeated_recovery_reloads_once_per_move(
    hass, mocker, scan, local_network
):
    """Ensure the old update listener is removed when the entry reloads."""
    entry = _make_entry(
        hass,
        state=ConfigEntryState.NOT_LOADED,
        poll_only=True,
        type="kogan_kahtp_heater",
        protocol_version=3.5,
    )
    mocker.patch("custom_components.tuya_local.device.TuyaLocalDevice.start")
    mocker.patch("tinytuya.Device.status", return_value={"dps": {"1": True}})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    reload_entry = mocker.spy(hass.config_entries, "async_schedule_reload")
    for ip in ("192.168.1.55", "192.168.1.56"):
        hass.data[DOMAIN][DEVID]["device"]._reset_cached_state()
        scan.return_value = _scan_result(ip=ip)
        await hass.data[DOMAIN][DATA_DISCOVERY]._async_sweep()
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_HOST] == ip
        reload_entry.assert_called_once_with(entry.entry_id)
        reload_entry.reset_mock()
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_sweep_setup_retry_and_multiple_offline(hass, mocker, scan, probe):
    """One scan covers both failed setup and a loaded device on a /23."""
    entry = _make_entry(hass, state=ConfigEntryState.SETUP_RETRY)
    other = _make_entry(
        hass, device_id="second", local_key="another-localkey", protocol_version=3.3
    )
    _set_device(hass, False, "second")
    scan.return_value["192.168.0.31"] = {
        "ip": "192.168.0.31",
        "gwId": "second",
        "version": 3.3,
    }
    reload_entry = mocker.patch.object(hass.config_entries, "async_schedule_reload")
    await TuyaLANRediscovery(hass)._async_sweep()

    scan.assert_called_once()
    assert probe.call_count == 2
    assert entry.data[CONF_HOST] == "192.168.1.55"
    assert not entry.options
    assert other.data[CONF_HOST] == "192.168.0.31"
    reload_entry.assert_called_once_with(entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state, data, online",
    [
        (ConfigEntryState.LOADED, {}, True),
        (ConfigEntryState.NOT_LOADED, {}, False),
        (ConfigEntryState.SETUP_IN_PROGRESS, {}, False),
        (ConfigEntryState.UNLOAD_IN_PROGRESS, {}, False),
        (ConfigEntryState.LOADED, {CONF_DEVICE_CID: "child"}, False),
        (ConfigEntryState.LOADED, {CONF_LOCAL_KEY: ""}, False),
        (ConfigEntryState.LOADED, {CONF_PROTOCOL_VERSION: 3.1}, False),
    ],
)
async def test_sweep_skips_ineligible_entries(hass, scan, state, data, online):
    _make_entry(hass, state=state, **data)
    _set_device(hass, online)
    await TuyaLANRediscovery(hass)._async_sweep()
    scan.assert_not_called()


@pytest.mark.asyncio
async def test_sweep_skips_shared_keys(hass, scan):
    _make_entry(hass)
    _make_entry(hass, device_id="second")
    await TuyaLANRediscovery(hass)._async_sweep()
    scan.assert_not_called()


@pytest.mark.asyncio
async def test_sweep_does_not_contact_another_live_device(hass, scan, probe):
    entry = _make_entry(hass)
    _make_entry(
        hass, host="192.168.1.55", device_id="other", local_key="another-localkey"
    )
    _set_device(hass, True, "other")
    await TuyaLANRediscovery(hass)._async_sweep()
    probe.assert_not_called()
    assert entry.data[CONF_HOST] == "192.168.1.10"


@pytest.mark.asyncio
async def test_sweep_ignores_transport_mismatch(hass, scan, probe):
    entry = _make_entry(hass, protocol_version=3.3)
    await TuyaLANRediscovery(hass)._async_sweep()
    probe.assert_not_called()
    assert entry.data[CONF_HOST] == "192.168.1.10"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "results",
    [
        {},
        _scan_result(),
        _scan_result(ip="172.18.0.1"),  # Docker bridge gateway from #5713
        _scan_result(ip="192.168.1.2"),  # HA itself
        _scan_result(ip="192.168.1.255"),
        _scan_result(ip="invalid"),
        _scan_result(ip="192.168.1.55") | _scan_result(ip="192.168.1.56"),
        {"192.168.1.55": {"ip": "192.168.1.56", "gwId": DEVID, "version": "3.3"}},
        _scan_result(ip="192.168.1.55", id="wrong"),
        _scan_result(ip="192.168.1.55", version="3.1"),
        _scan_result(gwid="another-device", ip="192.168.1.55"),
    ],
)
async def test_sweep_rejects_invalid_or_ambiguous_announcement(
    hass, mocker, scan, probe, results
):
    entry = _make_entry(hass)
    _patch_flow_init(hass, mocker)
    scan.return_value = results
    await TuyaLANRediscovery(hass)._async_sweep()
    await hass.async_block_till_done()
    probe.assert_not_called()
    assert entry.data[CONF_HOST] == "192.168.1.10"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        None,
        {},
        {"dps": {}},
        {"dps": "invalid"},
        {"Err": "904", "dps": {"1": True}},
        {"devId": "other", "dps": {"1": True}},
        {"gwId": "other", "dps": {"1": True}},
        TimeoutError(TESTKEY),
    ],
)
async def test_sweep_requires_verified_status(hass, scan, probe, reply, caplog):
    entry = _make_entry(hass)
    probe.return_value.status.side_effect = [reply]
    with caplog.at_level(logging.DEBUG, logger=discovery.__name__):
        await TuyaLANRediscovery(hass)._async_sweep()
    assert entry.data[CONF_HOST] == "192.168.1.10"
    assert TESTKEY not in caplog.text
    probe.return_value.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["online", "edited", "stopped", "unloaded"])
async def test_sweep_ignores_stale_probe(hass, scan, probe, mocker, change):
    entry = _make_entry(hass)
    device = _set_device(hass, False)
    disc = TuyaLANRediscovery(hass)
    original = hass.async_add_executor_job

    async def run(func, *args):
        result = await original(func, *args)
        if func is discovery._verify_device:
            if change == "online":
                device.has_returned_state = True
            elif change == "edited":
                hass.config_entries.async_update_entry(
                    entry, options={CONF_HOST: "192.168.1.95"}
                )
            elif change == "stopped":
                disc.async_stop()
            else:
                entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        return result

    mocker.patch.object(hass, "async_add_executor_job", side_effect=run)
    await disc._async_sweep()
    probe.return_value.status.assert_called_once()
    assert entry.data[CONF_HOST] == "192.168.1.10"
    if change == "edited":
        assert entry.options[CONF_HOST] == "192.168.1.95"


@pytest.mark.asyncio
async def test_start_is_idempotent_and_stop_cancels(hass, mocker):
    """async_start_discovery schedules the sweep + scan intervals; stop cancels both."""
    unsub_sweep = mocker.MagicMock()
    unsub_scan = mocker.MagicMock()
    track = mocker.patch(
        "custom_components.tuya_local.discovery.async_track_time_interval",
        side_effect=[unsub_sweep, unsub_scan],
    )

    await async_start_discovery(hass)
    rediscovery = hass.data[DOMAIN][DATA_DISCOVERY]
    assert isinstance(rediscovery, TuyaLANRediscovery)
    assert track.call_count == 2

    # Second call must not schedule more intervals (singleton).
    await async_start_discovery(hass)
    assert track.call_count == 2

    async_stop_discovery(hass)
    unsub_sweep.assert_called_once()
    unsub_scan.assert_called_once()
    assert DATA_DISCOVERY not in hass.data[DOMAIN]


def _fake_config(matches):
    """Minimal stand-in for a device config with a matches_product() method."""
    return type("Cfg", (), {"matches_product": lambda self, pid: matches})()


# @pytest.mark.asyncio
# async def test_product_scan_warns_once_on_unmatched_product(hass, caplog, mocker):
#     """An unmatched product id is logged at WARNING, once per device per run."""
#     _make_entry(hass, host="192.168.1.10")
#     mocker.patch(
#         "custom_components.tuya_local.discovery._scan_all",
#         return_value=_scan_result(),
#     )
#     mocker.patch(
#         "custom_components.tuya_local.discovery.get_config",
#         return_value=_fake_config(False),
#     )
#     _patch_flow_init(hass, mocker)
#     disc = TuyaLANRediscovery(hass)

#     with caplog.at_level(
#         logging.WARNING, logger="custom_components.tuya_local.discovery"
#     ):
#         await disc._async_discovery_scan()
#         await hass.async_block_till_done()
#         assert caplog.text.count("keyabc123") == 1
#         # A second scan must not warn again for the same device.
#         caplog.clear()
#         await disc._async_discovery_scan()
#         await hass.async_block_till_done()
#         assert "keyabc123" not in caplog.text


@pytest.mark.asyncio
async def test_product_scan_silent_when_product_matches(hass, caplog, mocker):
    """No warning when the product id is listed in the config."""
    _make_entry(hass, host="192.168.1.10")
    mocker.patch(
        "custom_components.tuya_local.discovery._scan_all",
        return_value=_scan_result(),
    )
    mocker.patch(
        "custom_components.tuya_local.discovery.get_config",
        return_value=_fake_config(True),
    )
    _patch_flow_init(hass, mocker)
    with caplog.at_level(
        logging.WARNING, logger="custom_components.tuya_local.discovery"
    ):
        await TuyaLANRediscovery(hass)._async_discovery_scan()
        await hass.async_block_till_done()
    assert "is not listed" not in caplog.text


@pytest.mark.asyncio
async def test_product_scan_skips_when_no_product_id(hass, mocker):
    """If the scan reports no product id, the config is not even looked up."""
    _make_entry(hass, host="192.168.1.10")
    mocker.patch(
        "custom_components.tuya_local.discovery._scan_all",
        return_value=_scan_result(product=None),
    )
    get_config = mocker.patch(
        "custom_components.tuya_local.discovery.get_config",
    )
    _patch_flow_init(hass, mocker)
    await TuyaLANRediscovery(hass)._async_discovery_scan()
    await hass.async_block_till_done()
    get_config.assert_not_called()


@pytest.mark.asyncio
async def test_product_scan_handles_missing_config(hass, caplog, mocker):
    """A missing config file must not warn or raise."""
    _make_entry(hass, host="192.168.1.10")
    mocker.patch(
        "custom_components.tuya_local.discovery._scan_all",
        return_value=_scan_result(),
    )
    mocker.patch(
        "custom_components.tuya_local.discovery.get_config",
        return_value=None,
    )
    _patch_flow_init(hass, mocker)
    with caplog.at_level(
        logging.WARNING, logger="custom_components.tuya_local.discovery"
    ):
        await TuyaLANRediscovery(hass)._async_discovery_scan()
        await hass.async_block_till_done()
    assert "keyabc123" not in caplog.text


@pytest.mark.asyncio
async def test_discovery_raises_flow_for_unknown_device(hass, mocker):
    """An unconfigured device on the LAN starts an integration_discovery flow."""
    mocker.patch(
        "custom_components.tuya_local.discovery._scan_all",
        return_value=_scan_result(gwid="bfunknown000000000", ip="192.168.1.99"),
    )
    init = _patch_flow_init(hass, mocker)

    await TuyaLANRediscovery(hass)._async_discovery_scan()
    await hass.async_block_till_done()

    init.assert_awaited_once()
    args, kwargs = init.call_args
    assert args[0] == DOMAIN
    assert kwargs["context"]["source"] == "integration_discovery"
    assert kwargs["data"][CONF_DEVICE_ID] == "bfunknown000000000"
    assert kwargs["data"][CONF_HOST] == "192.168.1.99"


@pytest.mark.asyncio
async def test_discovery_skips_configured_device(hass, mocker):
    """A device already configured is not offered for discovery again."""
    _make_entry(hass, host="192.168.1.10")  # DEVID is configured
    mocker.patch(
        "custom_components.tuya_local.discovery._scan_all",
        return_value=_scan_result(gwid=DEVID),
    )
    mocker.patch(
        "custom_components.tuya_local.discovery.get_config",
        return_value=_fake_config(True),
    )
    init = _patch_flow_init(hass, mocker)

    await TuyaLANRediscovery(hass)._async_discovery_scan()
    await hass.async_block_till_done()

    init.assert_not_awaited()


@pytest.mark.asyncio
async def test_discovery_raises_flow_only_once_per_device(hass, mocker):
    """Repeated scans do not spawn duplicate flows for the same new device."""
    mocker.patch(
        "custom_components.tuya_local.discovery._scan_all",
        return_value=_scan_result(gwid="bfunknown000000000", ip="192.168.1.99"),
    )
    init = _patch_flow_init(hass, mocker)
    disc = TuyaLANRediscovery(hass)

    await disc._async_discovery_scan()
    await hass.async_block_till_done()
    await disc._async_discovery_scan()
    await hass.async_block_till_done()

    assert init.await_count == 1


@pytest.mark.asyncio
async def test_discovery_scan_handles_empty_result(hass, mocker):
    """An empty scan (e.g. socket error) does nothing and does not raise."""
    _make_entry(hass, host="192.168.1.10")
    mocker.patch(
        "custom_components.tuya_local.discovery._scan_all",
        return_value={},
    )
    init = _patch_flow_init(hass, mocker)
    await TuyaLANRediscovery(hass)._async_discovery_scan()
    await hass.async_block_till_done()
    init.assert_not_awaited()


def test_module_exposes_expected_intervals():
    """Guard the cadences against accidental change."""
    assert discovery.SWEEP_INTERVAL.total_seconds() == 60
    assert discovery.SCAN_INTERVAL.total_seconds() == 600
