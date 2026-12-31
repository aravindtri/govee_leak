"""The GoveeLife Water Leak (H5059) integration."""
from __future__ import annotations

import asyncio
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr

from .api import GoveeAuthError, NeedsVerificationCode
from .const import DOMAIN
from .protocol import merge_gateways, parse_gateways
from .runtime import GoveeLeakRuntime

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.BUTTON,
]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up GoveeLife Water Leak from a config entry."""
    runtime = GoveeLeakRuntime(
        hass,
        entry,
        email=entry.data[CONF_EMAIL],
        password=entry.data[CONF_PASSWORD],
    )
    try:
        await runtime.async_setup()
    except asyncio.CancelledError:
        await _async_shutdown_quietly(runtime)
        raise
    except NeedsVerificationCode as err:
        await _async_shutdown_quietly(runtime)
        # Govee wants a fresh emailed code; the user must re-authenticate.
        raise ConfigEntryAuthFailed(
            "Govee requires a new email verification code"
        ) from err
    except GoveeAuthError as err:
        await _async_shutdown_quietly(runtime)
        raise ConfigEntryAuthFailed(str(err)) from err
    except Exception as err:  # noqa: BLE001
        await _async_shutdown_quietly(runtime)
        # Network blips, Govee 5xx, cert decode, etc. -> let HA retry later.
        raise ConfigEntryNotReady(f"Could not connect to Govee: {err}") from err

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = runtime

    try:
        _register_gateway_devices(hass, entry, runtime)
    except BaseException:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        await _async_shutdown_quietly(runtime)
        raise

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        # HA can return normally even when a platform failed to start
        # (the failure is logged, not propagated), which would report
        # success with no leak sensors. Each platform records itself
        # on the runtime when its setup completes; verify all of them
        # actually initialized, and roll back + retry if not.
        missing = {platform.value for platform in PLATFORMS} - (
            runtime.platforms_initialized
        )
        if missing:
            raise ConfigEntryNotReady(
                f"Govee leak platforms failed to initialize: {sorted(missing)}"
            )
    except BaseException:
        # The MQTT client and timers are already running, and HA does not
        # call async_unload_entry after a failed setup, so without this a
        # retry would leave a second connection running alongside the new
        # one. Some platforms may also have loaded before the failure or
        # cancellation: their entities are attached to this runtime, and
        # HA rejects setting the same entry up again while they remain,
        # so unload whatever started. Runtime shutdown is guaranteed in
        # the finally even if unloading platforms fails.
        # BaseException, not Exception: cancellation of platform setup
        # raises asyncio.CancelledError, which must clean up the same way.
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        try:
            await _async_unload_platforms_quietly(hass, entry)
        finally:
            await _async_shutdown_quietly(runtime)
        raise

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_cleanup_quietly(coro, description: str):
    """Run cleanup without masking the setup error that caused it.

    The cleanup is shielded: if setup was cancelled, awaiting it directly
    would raise CancelledError again before it finishes. Cancellation is
    re-raised once cleanup has finished, so the caller still sees the
    setup as cancelled. Ordinary cleanup failures are logged, not raised,
    so the original setup error is the one that propagates.
    """
    task = asyncio.ensure_future(coro)
    cancelled = False
    result = None
    while not task.done():
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Failed to %s after setup error", description)
            break
    if cancelled:
        # Cancellation that arrived during cleanup (e.g. after an
        # ordinary setup error) must not be swallowed by returning
        # the cleanup result.
        raise asyncio.CancelledError
    return result


async def _async_shutdown_quietly(runtime: GoveeLeakRuntime) -> None:
    """Shut a runtime down after a failed or cancelled setup."""
    await _async_cleanup_quietly(
        runtime.async_shutdown(), "shut down Govee leak runtime"
    )


async def _async_unload_platforms_quietly(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Unload any platforms that started during a failed setup."""
    unload_ok = await _async_cleanup_quietly(
        hass.config_entries.async_unload_platforms(entry, PLATFORMS),
        "unload Govee leak platforms",
    )
    if unload_ok is False:
        _LOGGER.warning(
            "Some Govee leak platforms failed to unload after setup error; "
            "shutting the runtime down anyway"
        )


def _register_gateway_devices(
    hass: HomeAssistant, entry: ConfigEntry, runtime: GoveeLeakRuntime
) -> None:
    """Register each gateway as its own HA device, before platforms load.

    Leak sensors link to their gateway with via_device_id, which takes the
    gateway's HA device registry id (the old identifier-tuple via_device
    parameter is deprecated and removed in HA 2027.8), so the gateway has
    to exist in the registry before any entity is added. The identifier
    keeps the (DOMAIN, gateway_device) pair the old via_device pointed at.
    """
    registry = dr.async_get(hass)
    for gateway in merge_gateways(runtime.gateways, parse_gateways(runtime.sensors)):
        device_info: dict = {
            "config_entry_id": entry.entry_id,
            "identifiers": {(DOMAIN, gateway.device)},
            "manufacturer": "Govee",
            "name": gateway.name or f"Govee Gateway {gateway.device[-5:]}",
        }
        if gateway.sku:
            device_info["model"] = gateway.sku
        device = registry.async_get_or_create(**device_info)
        runtime.gateway_device_ids[gateway.device] = device.id


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        runtime: GoveeLeakRuntime = hass.data[DOMAIN].pop(entry.entry_id)
        await runtime.async_shutdown()
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a device the account no longer reports.

    A replaced gateway (or a retired sensor) otherwise stays in the device
    registry forever, with no way to remove it short of deleting the whole
    integration. Devices still reported by the account cannot be removed:
    they would be re-registered on the next reload anyway.
    """
    runtime: GoveeLeakRuntime | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        # Entry not loaded: cannot tell active devices from retired ones.
        return False
    active = set(runtime.states)
    # Reported ids are protected even if model filtering skipped the
    # record (e.g. its sku went missing).
    active.update(runtime.reported_device_ids)
    active.update(gateway.device for gateway in runtime.gateways)
    active.update(
        sensor.gateway_device for sensor in runtime.sensors if sensor.gateway_device
    )
    return not any(
        identifier[0] == DOMAIN and identifier[1] in active
        for identifier in device_entry.identifiers
    )


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
