"""Discover new Tuya devices and recover changed LAN addresses.

Use one broadcast scan for all devices. Scan more frequently while a device
is offline, but never write an address based on a broadcast alone (#5713).
"""

import logging
from collections import Counter
from contextlib import closing
from datetime import timedelta
from ipaddress import IPv4Address, IPv4Interface

import tinytuya
from homeassistant.components.network import async_get_adapters
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY, ConfigEntryState
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_DEVICE_CID,
    CONF_DEVICE_ID,
    CONF_LOCAL_KEY,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DATA_DISCOVERY,
    DOMAIN,
)
from .helpers.device_config import get_config

_LOGGER = logging.getLogger(__name__)

SWEEP_INTERVAL = timedelta(seconds=60)
SCAN_INTERVAL = timedelta(minutes=10)
# Legacy 3.1 status can be plaintext. Only accept a single key-protected query.
_VERIFY_VERSIONS = ("3.3", "3.4", "3.5")


def _same_lan(current, candidate, adapters):
    """Require two unicast hosts on the same directly attached IPv4 network."""
    if not isinstance(current, str) or not isinstance(candidate, str):
        return False
    try:
        old = IPv4Address(current)
        new = IPv4Address(candidate)
    except ValueError:
        return False
    if not new.is_private or new.is_loopback or new.is_unspecified:
        return False

    # Use the actual prefix, including secondary interfaces on multi-homed hosts.
    interfaces = [
        IPv4Interface((addr["address"], addr["network_prefix"]))
        for adapter in adapters
        for addr in adapter["ipv4"]
    ]
    if any(new == interface.ip for interface in interfaces):
        return False
    return any(
        old in network
        and new in network
        and new not in (network.network_address, network.broadcast_address)
        for network in (interface.network for interface in interfaces)
    )


def _verify_device(config, ip, version):
    """Read status once using the stored key, independently of the live client."""
    device_id = config[CONF_DEVICE_ID]
    try:
        with closing(
            tinytuya.Device(
                device_id,
                ip,
                config[CONF_LOCAL_KEY],
                version=version,
                connection_timeout=3,
                connection_retry_limit=1,
                send_retry_limit=0,
            )
        ) as device:
            status = device.status()
    except Exception as err:
        # A failed probe is expected during an outage. Never log key or payload.
        _LOGGER.debug(
            "Could not verify rediscovered host %s: %s", ip, type(err).__name__
        )
        return False
    return (
        isinstance(status, dict)
        and not {"Err", "Error", "invalid_json"}.intersection(status)
        and isinstance(status.get("dps"), dict)
        and bool(status["dps"])
        and all(
            status.get(field, device_id) == device_id
            for field in ("devId", "gwId", "id")
        )
    )


def _scan_all():
    """Scan the LAN for all Tuya devices (blocking; run in executor).

    Returns tinytuya's dict keyed by IP, each value carrying ``gwId``,
    ``productKey`` and ``version``; an empty dict on any socket error.
    """
    try:
        return tinytuya.deviceScan(verbose=False, poll=False)
    except OSError:
        return {}


class TuyaLANRediscovery:
    """Active LAN discovery for Tuya devices."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._unsub_sweep = None
        self._unsub_scan = None
        self._scanning = False
        self._stopped = False
        # device ids already warned about an unmatched product id this run.
        self._warned_products = set()
        # gwIds an integration_discovery flow has already been raised for.
        self._discovered = set()

    @callback
    def async_start(self) -> None:
        """Begin periodic discovery tasks."""
        self._stopped = False
        if self._unsub_sweep is None:
            self._unsub_sweep = async_track_time_interval(
                self._hass, self._async_sweep, SWEEP_INTERVAL
            )
        if self._unsub_scan is None:
            self._unsub_scan = async_track_time_interval(
                self._hass, self._async_discovery_scan, SCAN_INTERVAL
            )

    @callback
    def async_stop(self, event=None) -> None:
        """Stop periodic discovery tasks."""
        self._stopped = True
        for attr in ("_unsub_sweep", "_unsub_scan"):
            unsub = getattr(self, attr)
            if unsub is not None:
                unsub()
                setattr(self, attr, None)

    def _online(self, device_id):
        device = self._hass.data.get(DOMAIN, {}).get(device_id, {}).get("device")
        return device is not None and device.has_returned_state

    def _recovery_targets(self):
        """Only standalone devices with a unique key can prove their identity."""
        entries = self._hass.config_entries.async_entries(DOMAIN)
        configs = [(entry, {**entry.data, **entry.options}) for entry in entries]
        keys = Counter(config.get(CONF_LOCAL_KEY) for _, config in configs)
        targets = {}
        for entry, config in configs:
            device_id = config.get(CONF_DEVICE_ID)
            key = config.get(CONF_LOCAL_KEY)
            if (
                not device_id
                or config.get(CONF_DEVICE_CID)
                or not key
                or keys[key] != 1
                or str(config.get(CONF_PROTOCOL_VERSION))
                not in ("auto", *_VERIFY_VERSIONS)
                or entry.disabled_by
                or entry.state
                not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
            ):
                continue
            if self._online(device_id):
                continue
            targets[device_id] = (entry, config)
        return targets

    async def _async_sweep(self, now=None) -> None:
        """Share the discovery scan even when many devices lose power at once."""
        await self._async_discovery_scan(only_if_offline=True)

    async def _async_discovery_scan(self, now=None, *, only_if_offline=False) -> None:
        """Discover new devices and verify changed addresses for offline entries."""
        if self._scanning or self._stopped:
            return
        targets = self._recovery_targets()
        if only_if_offline and not targets:
            return

        self._scanning = True
        try:
            found = await self._hass.async_add_executor_job(_scan_all)
            if not found or self._stopped or self._hass.is_stopping:
                return

            configured = {
                entry.data.get(CONF_DEVICE_ID)
                for entry in self._hass.config_entries.async_entries(DOMAIN)
            }
            counts = Counter(info.get("gwId") for info in found.values())
            for ip, info in found.items():
                gwid = info.get("gwId")
                if not gwid or counts[gwid] != 1:
                    continue
                if gwid not in configured:
                    self._discover_new(gwid, info)
                elif gwid in targets and info.get("ip") == ip:
                    entry, config = targets[gwid]
                    if ip != config.get(CONF_HOST):
                        await self._async_recover(entry, config, ip, info)
        finally:
            self._scanning = False

    async def _async_recover(self, entry, config, ip, info):
        """Commit a verified address only while the original entry is offline."""
        device_id = config[CONF_DEVICE_ID]
        current = config.get(CONF_HOST)
        version = str(info.get("version"))
        if (
            version not in _VERIFY_VERSIONS
            or str(config.get(CONF_PROTOCOL_VERSION)) not in ("auto", version)
            or info.get("id", device_id) != device_id
            or not _same_lan(current, ip, await async_get_adapters(self._hass))
        ):
            return

        def still_offline():
            if self._stopped or self._hass.is_stopping:
                return False
            if self._recovery_targets().get(device_id) != (entry, config):
                return False
            # Do not interrupt a healthy client if another device claims its IP.
            return not any(
                other.options.get(CONF_HOST, other.data.get(CONF_HOST)) == ip
                and self._online(other.data.get(CONF_DEVICE_ID))
                for other in self._hass.config_entries.async_entries(DOMAIN)
            )

        if not still_offline():
            return
        verified = await self._hass.async_add_executor_job(
            _verify_device, config, ip, float(version)
        )
        if not verified or not still_offline():
            return

        _LOGGER.warning(
            "%s: LAN IP changed to %s (was %s); updating configuration",
            entry.title,
            ip,
            current,
        )
        options = entry.options
        if CONF_HOST in options:
            options = {**options, CONF_HOST: ip}
        self._hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: ip}, options=options
        )
        # Loaded entries have an update listener. Failed setup has none yet.
        if entry.state is ConfigEntryState.SETUP_RETRY:
            self._hass.config_entries.async_schedule_reload(entry.entry_id)

    async def _check_product(self, entry, product_id) -> None:
        """Warn once per run when a configured device's product id is unlisted."""
        device_id = entry.data.get(CONF_DEVICE_ID)
        config_type = entry.data.get(CONF_TYPE)
        if not product_id or not config_type or device_id in self._warned_products:
            return
        config = await self._hass.async_add_executor_job(get_config, config_type)
        if config is None or config.matches_product(product_id):
            return
        # WARNING so it is visible under HA's default log level; once per device
        # per run to avoid noise.
        self._warned_products.add(device_id)
        _LOGGER.warning(
            "%s: device product id %s is not listed in its config (%s); "
            "if your device is an exact match for the config please report Product Details it so support can be improved",
            entry.title,
            product_id,
            config_type,
        )

    @callback
    def _discover_new(self, gwid, info) -> None:
        """Raise an integration_discovery flow for a not-yet-configured device."""
        if gwid in self._discovered:
            return
        self._discovered.add(gwid)
        self._hass.async_create_task(
            self._hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_INTEGRATION_DISCOVERY},
                data={
                    CONF_DEVICE_ID: gwid,
                    CONF_HOST: info.get("ip"),
                    "product_id": info.get("productKey"),
                    "version": info.get("version"),
                },
            )
        )


async def async_start_discovery(hass: HomeAssistant) -> None:
    """Start the shared LAN discovery service if not already running."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    if domain_data.get(DATA_DISCOVERY) is not None:
        return

    rediscovery = TuyaLANRediscovery(hass)
    domain_data[DATA_DISCOVERY] = rediscovery
    rediscovery.async_start()


@callback
def async_stop_discovery(hass: HomeAssistant) -> None:
    """Stop the shared LAN discovery service if running."""
    domain_data = hass.data.get(DOMAIN, {})
    rediscovery = domain_data.pop(DATA_DISCOVERY, None)
    if rediscovery is not None:
        rediscovery.async_stop()
