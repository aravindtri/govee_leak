"""Setup/device-link tests with Home Assistant stubbed out.

Like test_protocol.py these run under a plain ``pytest`` with no HA install:
the HA modules, the cloud ``api`` module and the MQTT ``runtime`` module are
replaced with fakes, while the real ``__init__``, ``entity``, ``const`` and
``protocol`` code is loaded and exercised.
"""
from __future__ import annotations

import asyncio
import enum
import importlib.util
import pathlib
import sys
import types
from dataclasses import dataclass

_DIR = (
    pathlib.Path(__file__).resolve().parents[1]
    / "custom_components"
    / "govee_leak"
)
_PKG = "_govee_leak_setup_test"


class _Platform(enum.Enum):
    BINARY_SENSOR = "binary_sensor"
    SENSOR = "sensor"
    BUTTON = "button"


class _ConfigEntryAuthFailed(Exception):
    pass


class _ConfigEntryNotReady(Exception):
    pass


def _stub(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def _device_info(**kwargs):
    # Mirror HA: the deprecated identifier tuple must never come back, and
    # via_device_id is either a registered id or None (clearing the link).
    assert "via_device" not in kwargs
    return kwargs


_stub("homeassistant")
_stub("homeassistant.config_entries", ConfigEntry=object)
_stub(
    "homeassistant.const",
    CONF_EMAIL="email",
    CONF_PASSWORD="password",
    Platform=_Platform,
)
_stub("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
_stub(
    "homeassistant.exceptions",
    ConfigEntryAuthFailed=_ConfigEntryAuthFailed,
    ConfigEntryNotReady=_ConfigEntryNotReady,
)
_helpers = _stub("homeassistant.helpers")
_device_registry = _stub(
    "homeassistant.helpers.device_registry",
    DeviceEntry=object,
    DeviceInfo=_device_info,
    async_get=lambda hass: hass.registry,
)
_helpers.device_registry = _device_registry
_stub(
    "homeassistant.helpers.dispatcher",
    async_dispatcher_connect=lambda *args: None,
    async_dispatcher_send=lambda *args: None,
)
_stub("homeassistant.helpers.entity", Entity=object)
_stub(
    "homeassistant.helpers.event",
    async_track_time_interval=lambda *args: None,
)


_loaded: set = set()


def _load(name: str):
    full = f"{_PKG}.{name}" if name else _PKG
    if full in _loaded:
        return sys.modules[full]
    path = _DIR / ("__init__.py" if not name else f"{name}.py")
    spec = importlib.util.spec_from_file_location(
        full, path, submodule_search_locations=[str(_DIR)] if not name else None
    )
    # The package module itself is created below before its submodules load,
    # so reuse it and execute __init__.py into it rather than replacing it.
    module = sys.modules.get(full) or importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    _loaded.add(full)
    return module


if _PKG not in sys.modules:
    _pkg = types.ModuleType(_PKG)
    _pkg.__path__ = [str(_DIR)]
    sys.modules[_PKG] = _pkg

const = _load("const")
protocol = _load("protocol")


@dataclass
class _SensorState:
    sensor: object
    leak: bool | None = None
    battery: int | None = None
    available: bool = False


class _FakeRuntime:
    """Stand-in for GoveeLeakRuntime: no cloud, no MQTT, records shutdown."""

    instances: list = []
    sensors_to_load: list = []
    setup_error: Exception | None = None
    shutdown_gate: asyncio.Event | None = None
    shutdown_started: asyncio.Event | None = None
    shutdown_completed: bool = False

    def __init__(self, hass, entry, email, password) -> None:
        self.hass = hass
        self.entry = entry
        self.states: dict = {}
        self.gateway_device_ids: dict = {}
        self.shutdown_calls = 0
        _FakeRuntime.instances.append(self)

    @property
    def sensors(self):
        return [state.sensor for state in self.states.values()]

    async def async_setup(self) -> None:
        for sensor in _FakeRuntime.sensors_to_load:
            self.states[sensor.device] = _SensorState(sensor=sensor)
        if _FakeRuntime.setup_error is not None:
            raise _FakeRuntime.setup_error

    async def async_shutdown(self) -> None:
        self.shutdown_calls += 1
        if _FakeRuntime.shutdown_started is not None:
            _FakeRuntime.shutdown_started.set()
        if _FakeRuntime.shutdown_gate is not None:
            await _FakeRuntime.shutdown_gate.wait()
        _FakeRuntime.shutdown_completed = True


class _GoveeAuthError(Exception):
    pass


class _NeedsVerificationCode(Exception):
    pass


_stub(f"{_PKG}.api", GoveeAuthError=_GoveeAuthError, NeedsVerificationCode=_NeedsVerificationCode)
_stub(
    f"{_PKG}.runtime",
    GoveeLeakRuntime=_FakeRuntime,
    SensorState=_SensorState,
)

entity = _load("entity")
integration = _load("")


def _sensor(device: str, gateway: str = "GW1", sno: int = 0):
    return protocol.LeakSensor(
        device=device,
        name=f"Sensor {device}",
        sno=sno,
        gateway_device=gateway,
        gateway_sku="H5044" if gateway else "",
        gateway_topic="GD/topic" if gateway else "",
        battery=90,
        gateway_name="Hallway Gateway" if gateway else "",
    )


class _Registry:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list = []

    def async_get_or_create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        identifier = next(iter(kwargs["identifiers"]))[1]
        return types.SimpleNamespace(id=f"ha-{identifier}")


class _Hass:
    def __init__(self, registry: _Registry) -> None:
        self.data: dict = {}
        self.registry = registry
        self.forwarded: list = []

        async def _forward(entry, platforms):
            self.forwarded.append((entry.entry_id, list(platforms)))

        self.config_entries = types.SimpleNamespace(
            async_forward_entry_setups=_forward
        )


def _entry():
    return types.SimpleNamespace(
        entry_id="entry-1",
        data={"email": "user@example.com", "password": "secret"},
        async_on_unload=lambda func: None,
        add_update_listener=lambda listener: listener,
    )


def _reset_fake_runtime(sensors, setup_error=None) -> None:
    _FakeRuntime.instances = []
    _FakeRuntime.sensors_to_load = sensors
    _FakeRuntime.setup_error = setup_error
    _FakeRuntime.shutdown_gate = None
    _FakeRuntime.shutdown_started = None
    _FakeRuntime.shutdown_completed = False


# -- unpaired sensors clear their gateway link ---------------------------- #


def test_unpaired_sensor_clears_via_device_on_reload():
    runtime = _FakeRuntime(None, None, "e", "p")
    runtime.states = {
        "S1": _SensorState(sensor=_sensor("S1", sno=0)),
        "S2": _SensorState(sensor=_sensor("S2", sno=1)),
    }
    runtime.gateway_device_ids = {"GW1": "ha-GW1"}

    # First load: both sensors link to the shared gateway.
    assert entity.GoveeLeakEntity(runtime, "S1")._attr_device_info[
        "via_device_id"
    ] == "ha-GW1"
    assert entity.GoveeLeakEntity(runtime, "S2")._attr_device_info[
        "via_device_id"
    ] == "ha-GW1"

    # Reload after S1 is unpaired in the Govee app. The gateway is still
    # registered (S2 uses it), but S1 must explicitly clear its link:
    # omitting via_device_id would preserve the stale gateway in HA.
    runtime.states["S1"] = _SensorState(sensor=_sensor("S1", gateway="", sno=0))
    unpaired = entity.GoveeLeakEntity(runtime, "S1")._attr_device_info
    assert "via_device_id" in unpaired
    assert unpaired["via_device_id"] is None
    assert entity.GoveeLeakEntity(runtime, "S2")._attr_device_info[
        "via_device_id"
    ] == "ha-GW1"


# -- failed setup must not leak the runtime -------------------------------- #


def test_failed_gateway_registration_shuts_down_runtime():
    _reset_fake_runtime([_sensor("S1")])
    hass = _Hass(_Registry(error=RuntimeError("registry boom")))
    try:
        asyncio.run(integration.async_setup_entry(hass, _entry()))
    except RuntimeError as err:
        assert str(err) == "registry boom"
    else:  # pragma: no cover
        raise AssertionError("setup should have re-raised the registry error")

    runtime = _FakeRuntime.instances[-1]
    assert runtime.shutdown_calls == 1
    assert "entry-1" not in hass.data.get(const.DOMAIN, {})
    assert hass.forwarded == []


def test_failed_runtime_setup_shuts_down_runtime():
    _reset_fake_runtime([_sensor("S1")], setup_error=RuntimeError("cloud down"))
    hass = _Hass(_Registry())
    try:
        asyncio.run(integration.async_setup_entry(hass, _entry()))
    except _ConfigEntryNotReady:
        pass
    else:  # pragma: no cover
        raise AssertionError("setup should have raised ConfigEntryNotReady")

    runtime = _FakeRuntime.instances[-1]
    assert runtime.shutdown_calls == 1
    assert hass.forwarded == []


def test_successful_setup_registers_gateway_and_forwards():
    _reset_fake_runtime([_sensor("S1"), _sensor("S2", sno=1)])
    hass = _Hass(_Registry())
    assert asyncio.run(integration.async_setup_entry(hass, _entry())) is True

    runtime = _FakeRuntime.instances[-1]
    assert runtime.gateway_device_ids == {"GW1": "ha-GW1"}
    assert runtime.shutdown_calls == 0
    assert hass.data[const.DOMAIN]["entry-1"] is runtime
    assert len(hass.forwarded) == 1
    # One gateway device registered, shared by both sensors.
    assert len(hass.registry.calls) == 1
    assert hass.registry.calls[0]["identifiers"] == {(const.DOMAIN, "GW1")}


# -- retired devices can be deleted ---------------------------------------- #


def test_remove_config_entry_device_only_for_retired_devices():
    runtime = _FakeRuntime(None, None, "e", "p")
    runtime.states = {"S1": _SensorState(sensor=_sensor("S1"))}
    hass = _Hass(_Registry())
    hass.data[const.DOMAIN] = {"entry-1": runtime}
    entry = _entry()

    def removable(identifier: str) -> bool:
        device_entry = types.SimpleNamespace(
            identifiers={(const.DOMAIN, identifier)}
        )
        return asyncio.run(
            integration.async_remove_config_entry_device(hass, entry, device_entry)
        )

    assert removable("GW1") is False  # gateway still in use
    assert removable("S1") is False  # sensor still reported
    assert removable("OLD-GW") is True  # replaced gateway
    assert removable("OLD-SENSOR") is True  # retired sensor

    # Entry not loaded: cannot tell active from retired, refuse.
    hass.data[const.DOMAIN] = {}
    assert removable("OLD-GW") is False


def test_cancelled_platform_setup_shuts_down_runtime():
    """HA cancelling platform setup must not leak MQTT client/timers.

    CancelledError is a BaseException, so it bypasses ``except Exception``;
    cleanup must run anyway, survive a second cancellation while shutdown
    is in progress, and then re-raise the cancellation.
    """
    _reset_fake_runtime([_sensor("S1")])
    hass = _Hass(_Registry())

    async def _run():
        _FakeRuntime.shutdown_gate = asyncio.Event()
        _FakeRuntime.shutdown_started = asyncio.Event()
        forwarding = asyncio.Event()

        async def _hang(entry, platforms):
            forwarding.set()
            await asyncio.Event().wait()

        hass.config_entries.async_forward_entry_setups = _hang
        task = asyncio.ensure_future(
            integration.async_setup_entry(hass, _entry())
        )
        await forwarding.wait()
        task.cancel()
        # Cleanup starts; cancel again while shutdown is still running.
        await _FakeRuntime.shutdown_started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not _FakeRuntime.shutdown_completed
        _FakeRuntime.shutdown_gate.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:  # pragma: no cover
            raise AssertionError("setup should have re-raised CancelledError")

    asyncio.run(_run())
    runtime = _FakeRuntime.instances[-1]
    assert runtime.shutdown_calls == 1
    assert _FakeRuntime.shutdown_completed is True
    assert "entry-1" not in hass.data.get(const.DOMAIN, {})


def test_cancelled_runtime_setup_shuts_down_and_reraises():
    _reset_fake_runtime(
        [_sensor("S1")], setup_error=asyncio.CancelledError()
    )
    hass = _Hass(_Registry())
    try:
        asyncio.run(integration.async_setup_entry(hass, _entry()))
    except asyncio.CancelledError:
        pass
    else:  # pragma: no cover
        raise AssertionError("cancellation should propagate, not be converted")

    runtime = _FakeRuntime.instances[-1]
    assert runtime.shutdown_calls == 1
    assert hass.forwarded == []
