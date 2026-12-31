"""Base entity for the GoveeLife Water Leak integration."""
from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, LEAK_SKU, SIGNAL_AVAILABILITY, SIGNAL_UPDATE
from .runtime import GoveeLeakRuntime, SensorState


class GoveeLeakEntity(Entity):
    """Common base wiring device info, availability, and dispatcher updates."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, runtime: GoveeLeakRuntime, device: str) -> None:
        self._runtime = runtime
        self._device = device
        self._state: SensorState = runtime.states[device]
        sensor = self._state.sensor
        # via_device_id needs the gateway's HA device registry id, so the
        # gateway device is registered in async_setup_entry before any
        # platform loads. Always pass the key: HA preserves omitted fields,
        # so a sensor unpaired from its gateway would keep the stale link
        # unless via_device_id=None explicitly clears it.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device)},
            name=sensor.name,
            manufacturer="Govee",
            model=LEAK_SKU,
            via_device_id=runtime.gateway_device_ids.get(sensor.gateway_device),
        )

    @property
    def available(self) -> bool:
        return self._state.available

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_UPDATE}_{self._device}",
                self._handle_update,
            )
        )
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{SIGNAL_AVAILABILITY}_{self._device}",
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()
