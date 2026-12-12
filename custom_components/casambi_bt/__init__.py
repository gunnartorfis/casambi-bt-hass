"""The Casambi Bluetooth integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from datetime import timedelta
import logging
from pathlib import Path
from time import monotonic
from typing import Final

from CasambiBt import Casambi, Group, Scene, Unit, UnitControlType
from CasambiBt.errors import (
    AuthenticationError,
    BluetoothError,
    ConnectionStateError,
    NetworkNotFoundError,
)

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.httpx_client import get_async_client

from .const import DOMAIN, PLATFORMS

_LOGGER: Final = logging.getLogger(__name__)
FORK_VERSION: Final = "0.2.2.post4"


class ForkDiagnosticLogger(logging.LoggerAdapter):
    """Identify the running fork on every diagnostic record."""

    def process(self, msg, kwargs):
        """Prefix all levels while preserving lazy logging arguments."""
        return f"[GUNNARTORFIS_CASAMBI_FORK version={FORK_VERSION}] {msg}", kwargs


_DIAG_LOGGER: Final = ForkDiagnosticLogger(
    logging.getLogger(f"{__name__}.diagnostics"), {}
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Casambi Bluetooth from a config entry."""
    _DIAG_LOGGER.info(
        "CASAMBI_DIAG fork_loaded origin=https://github.com/gunnartorfis/casambi-bt-hass upstream_base=v0.2.2"
    )
    api = CasambiApi(hass, entry, entry.data[CONF_ADDRESS], entry.data[CONF_PASSWORD])
    await api.connect()
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = api

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(
        async_track_time_interval(hass, api.check_connection, timedelta(seconds=60))
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        await hass.data[DOMAIN][entry.entry_id].disconnect()
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


def get_cache_dir(hass: HomeAssistant) -> Path:
    """Return the cache dir that should be used by CasambiBt."""
    conf_path = Path(hass.config.config_dir)
    return conf_path / ".storage" / DOMAIN


class CasambiApi:
    """Defines a Casambi API."""

    def __init__(
        self,
        hass: HomeAssistant,
        conf_entry: ConfigEntry,
        address: str,
        password: str,
    ) -> None:
        """Initialize a Casambi API."""

        self.hass = hass
        self.conf_entry = conf_entry
        self.address = address
        self.password = password
        self.casa: Casambi = Casambi(get_async_client(hass), get_cache_dir(hass))

        self._callback_map: dict[int, list[Callable[[Unit], None]]] = {}
        self._cancel_bluetooth_callback: Callable[[], None] | None = None
        self._reconnect_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_enabled = False
        self.casa.registerDisconnectCallback(self._casa_disconnect)
        self.casa.registerUnitChangedHandler(self._unit_changed_handler)
        self._connected_at: float | None = None
        self._last_unit_update: float | None = None
        self._last_advertisement: float | None = None
        self._last_advertisement_log = 0.0
        self._connection_attempt = 0

    @callback
    def log_health(self, _now=None) -> None:
        """Record allowlisted state without credentials or Bluetooth payloads."""
        try:
            self._log_health()
        except Exception as err:  # noqa: BLE001 - Logging must not interrupt control.
            _DIAG_LOGGER.debug(
                "CASAMBI_DIAG snapshot_unavailable error_type=%s", type(err).__name__
            )

    def _log_health(self) -> None:
        now = monotonic()
        info = bluetooth.async_last_service_info(
            self.hass, self.address, connectable=True
        )
        try:
            units = list(self.casa.units)
            online_units = sum(unit.online for unit in units)
            total_units = len(units)
        except ConnectionStateError:
            online_units = None
            total_units = None
        proxies = {
            state.entity_id: state.state
            for state in self.hass.states.async_all("update")
            if "bluetooth_proxy" in state.entity_id
        }
        _DIAG_LOGGER.info(
            "CASAMBI_DIAG health address=%s connected=%s connected_age_s=%s "
            "unit_update_age_s=%s advertisement_age_s=%s observed_source=%s "
            "rssi=%s online_units=%s total_units=%s reconnect_locked=%s proxy_updates=%s",
            self.address,
            self.casa.connected,
            (
                round(now - self._connected_at, 1)
                if self._connected_at is not None
                else None
            ),
            (
                round(now - self._last_unit_update, 1)
                if self._last_unit_update is not None
                else None
            ),
            (
                round(now - self._last_advertisement, 1)
                if self._last_advertisement is not None
                else None
            ),
            info.source if info is not None else None,
            info.rssi if info is not None else None,
            online_units,
            total_units,
            self._reconnect_lock.locked(),
            proxies,
        )

    @contextmanager
    def trace_command(self, entity_id: str | None, operation: str):
        """Measure a command without logging its payload or exception text."""
        started = monotonic()
        _DIAG_LOGGER.info(
            "CASAMBI_DIAG command_start entity=%s operation=%s connected=%s",
            entity_id,
            operation,
            self.casa.connected,
        )
        try:
            yield
        except Exception as err:
            _DIAG_LOGGER.error(
                "CASAMBI_DIAG command_failed entity=%s operation=%s elapsed_s=%.3f error_type=%s",
                entity_id,
                operation,
                monotonic() - started,
                type(err).__name__,
            )
            self.log_health()
            raise
        else:
            _DIAG_LOGGER.info(
                "CASAMBI_DIAG command_returned entity=%s operation=%s elapsed_s=%.3f",
                entity_id,
                operation,
                monotonic() - started,
            )

    def _register_bluetooth_callback(self) -> None:
        self._cancel_bluetooth_callback = bluetooth.async_register_callback(
            self.hass,
            self._bluetooth_callback,
            {"address": self.address, "connectable": True},
            bluetooth.BluetoothScanningMode.ACTIVE,
        )

    async def connect(self) -> None:
        """Connect to the Casmabi network."""
        started = monotonic()
        self._connection_attempt += 1
        _DIAG_LOGGER.info(
            "CASAMBI_DIAG connect_start address=%s attempt=%s",
            self.address,
            self._connection_attempt,
        )
        self.log_health()
        try:
            device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if not device:
                raise NetworkNotFoundError  # noqa: TRY301

            await self.casa.connect(device, self.password)
            self._connected_at = monotonic()
            _DIAG_LOGGER.info(
                "CASAMBI_DIAG connect_success address=%s elapsed_s=%.3f",
                self.address,
                monotonic() - started,
            )
            self.log_health()
        except BluetoothError as err:
            _DIAG_LOGGER.warning(
                "CASAMBI_DIAG connect_failed address=%s elapsed_s=%.3f error_type=%s",
                self.address,
                monotonic() - started,
                type(err).__name__,
            )
            raise ConfigEntryNotReady("Failed to use bluetooth") from err
        except NetworkNotFoundError as err:
            _DIAG_LOGGER.warning(
                "CASAMBI_DIAG connect_failed address=%s elapsed_s=%.3f error_type=%s",
                self.address,
                monotonic() - started,
                type(err).__name__,
            )
            raise ConfigEntryNotReady(
                f"Network with address {self.address} wasn't found"
            ) from err
        except AuthenticationError as err:
            _DIAG_LOGGER.warning(
                "CASAMBI_DIAG connect_failed address=%s elapsed_s=%.3f error_type=%s",
                self.address,
                monotonic() - started,
                type(err).__name__,
            )
            raise ConfigEntryAuthFailed(
                f"Failed to authenticate to network {self.address}"
            ) from err
        except Exception as err:  # pylint: disable=broad-except
            _DIAG_LOGGER.warning(
                "CASAMBI_DIAG connect_failed address=%s elapsed_s=%.3f error_type=%s",
                self.address,
                monotonic() - started,
                type(err).__name__,
            )
            raise ConfigEntryError(
                f"Unexpected error creating network {self.address}"
            ) from err

        # Only register bluetooth callback after connection.
        # Otherwise we get an immediate callback and attempt two connections at once.
        if not self._cancel_bluetooth_callback:
            self._register_bluetooth_callback()
            self._reconnect_enabled = True

    @property
    def available(self) -> bool:
        """Return True if the controller is available."""
        return self.casa.connected

    def get_units(
        self, control_types: list[UnitControlType] | None = None
    ) -> Iterable[Unit]:
        """Return all units in the network optionally filtered by control type."""

        if not control_types:
            return self.casa.units

        return filter(
            lambda u: any(uc.type in control_types for uc in u.unitType.controls),  # type: ignore[arg-type]
            self.casa.units,
        )

    def get_groups(self) -> Iterable[Group]:
        """Return all groups in the network."""

        return self.casa.groups

    def get_scenes(self) -> Iterable[Scene]:
        """Return all scenes in the network."""

        return self.casa.scenes

    async def disconnect(self) -> None:
        """Disconnects from the controller and disables automatic reconnect."""
        _DIAG_LOGGER.info(
            "CASAMBI_DIAG intentional_disconnect address=%s", self.address
        )
        self._reconnect_enabled = False
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            await asyncio.gather(self._reconnect_task, return_exceptions=True)
        async with self._reconnect_lock:
            if self._cancel_bluetooth_callback is not None:
                self._cancel_bluetooth_callback()
                self._cancel_bluetooth_callback = None

            # This needs to happen before we disconnect.
            # We don't want to be informed about disconnects initiated by us.
            self.casa.unregisterDisconnectCallback(self._casa_disconnect)

            try:
                await self.casa.disconnect()
            except Exception:
                _LOGGER.exception("Error during disconnect.")
            self.casa.unregisterUnitChangedHandler(self._unit_changed_handler)

    @callback
    def check_connection(self, _now=None) -> None:
        """Recover if the SDK lost the connection without a callback."""
        self.log_health()
        if not self.casa.connected:
            self._schedule_reconnect(0)

    @callback
    def _casa_disconnect(self) -> None:
        # The SDK can still report connected while delivering this callback.
        _DIAG_LOGGER.warning(
            "CASAMBI_DIAG disconnect_callback address=%s", self.address
        )
        self.log_health()
        self._schedule_reconnect(30)

    def _schedule_reconnect(self, delay: int) -> None:
        if not self._reconnect_enabled or (
            self._reconnect_task and not self._reconnect_task.done()
        ):
            return
        self._reconnect_task = self.conf_entry.async_create_background_task(
            self.hass, self._recover(delay), "Casambi reconnect"
        )

    async def _recover(self, delay: int) -> None:
        """Retry independently of Bluetooth advertisements, once per network."""
        while self._reconnect_enabled:
            await asyncio.sleep(delay)
            if not self._reconnect_enabled or self.casa.connected:
                return
            try:
                async with asyncio.timeout(90):
                    await self.try_reconnect()
            except ConfigEntryAuthFailed:
                self._reconnect_enabled = False
                _DIAG_LOGGER.warning("CASAMBI_DIAG reconnect_needs_reauth")
                self.conf_entry.async_start_reauth(self.hass)
                return
            except Exception as err:  # noqa: BLE001 - SDK and transport errors vary.
                _DIAG_LOGGER.warning(
                    "CASAMBI_DIAG reconnect_failed error_type=%s", type(err).__name__
                )
            else:
                if self.casa.connected:
                    return
            delay = min(300, max(30, delay * 2))
            _DIAG_LOGGER.info("CASAMBI_DIAG retry_scheduled delay_s=%s", delay)

    async def try_reconnect(self) -> None:
        """Clean up the previous session before reconnecting."""
        async with self._reconnect_lock:
            try:
                await self.casa.disconnect()
            # HACK: This is a workaround for https://github.com/lkempf/casambi-bt-hass/issues/26
            # We don't actually need to disconnect except to clean up so this should be ok to ignore.
            except AttributeError:
                _LOGGER.debug("Unexpected failure during disconnect.")
            await self.connect()

    def register_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Register a callback for unit updates.

        :param unit: The unit for which changes should be reported.
        :param c: The callback.
        """
        self._callback_map.setdefault(unit.deviceId, []).append(c)

    def unregister_unit_updates(self, unit: Unit, c: Callable[[Unit], None]) -> None:
        """Unregister a callback for unit updates.

        :param unit: The unit for which changes should no longer be reported.
        :param c: The callback.
        """
        self._callback_map[unit.deviceId].remove(c)

    @callback
    def _unit_changed_handler(self, unit: Unit) -> None:
        self._last_unit_update = monotonic()
        _DIAG_LOGGER.debug(
            "CASAMBI_DIAG unit_update id=%s online=%s has_state=%s",
            unit.deviceId,
            unit.online,
            unit.state is not None,
        )
        if unit.deviceId not in self._callback_map:
            return
        for c in self._callback_map[unit.deviceId]:
            c(unit)

    @callback
    def _bluetooth_callback(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        _change: bluetooth.BluetoothChange,
    ) -> None:
        self._last_advertisement = monotonic()
        if self._last_advertisement - self._last_advertisement_log >= 60:
            self._last_advertisement_log = self._last_advertisement
            _DIAG_LOGGER.debug(
                "CASAMBI_DIAG advertisement address=%s source=%s rssi=%s connectable=%s",
                self.address,
                service_info.source,
                service_info.rssi,
                service_info.connectable,
            )
        if not self.casa.connected and service_info.connectable:
            self._schedule_reconnect(0)
