"""Runtime race/availability tests with Home Assistant stubbed out.

The real ``runtime``, ``protocol`` and ``const`` code is loaded; the HA
modules, the cloud ``api`` module and the MQTT ``iot`` module are fakes.
Executor jobs run on a real thread, like HA's, so cancelling a waiter
does not stop the worker -- which is exactly the race under test.
sys.modules is restored after loading so stubs cannot leak into other
test files.
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import threading
import types

_DIR = (
    pathlib.Path(__file__).resolve().parents[1]
    / "custom_components"
    / "govee_leak"
)
_PKG = "_govee_leak_runtime_test"

_STUB_NAMES = [
    "homeassistant",
    "homeassistant.config_entries",
    "homeassistant.core",
    "homeassistant.helpers",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.event",
    _PKG,
    f"{_PKG}.api",
    f"{_PKG}.const",
    f"{_PKG}.iot",
    f"{_PKG}.protocol",
    f"{_PKG}.runtime",
]
_saved_modules = {name: sys.modules.get(name) for name in _STUB_NAMES}


def _stub(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


try:
    _helpers = _stub("homeassistant.helpers")
    _stub("homeassistant")
    _stub("homeassistant.config_entries", ConfigEntry=object)
    _stub("homeassistant.core", HomeAssistant=object, callback=lambda func: func)
    _stub(
        "homeassistant.helpers.dispatcher",
        async_dispatcher_send=lambda *args: None,
    )
    _stub(
        "homeassistant.helpers.event",
        async_track_time_interval=lambda *args: (lambda: None),
    )
    sys.modules["homeassistant"].helpers = _helpers


    class _FakeCreds:
        token = "token"


    class _FakeCloud:
        """Blocking cloud fake; authenticate can be gated on an event."""

        device_list_payload: dict = {"devices": []}
        auth_gate: threading.Event | None = None
        auth_started: threading.Event | None = None

        def __init__(self, email, password) -> None:
            pass

        def authenticate(self, code=None):
            if _FakeCloud.auth_started is not None:
                _FakeCloud.auth_started.set()
            if _FakeCloud.auth_gate is not None:
                _FakeCloud.auth_gate.wait(timeout=10)
            return _FakeCreds()

        def device_list(self, token):
            return _FakeCloud.device_list_payload


    class _FakeIotClient:
        """MQTT fake whose start() can block in the executor thread."""

        instances: list = []
        start_gate: threading.Event | None = None
        stop_error: Exception | None = None
        stop_gate: threading.Event | None = None
        stop_started: threading.Event | None = None
        start_started: threading.Event | None = None

        def __init__(self, creds, on_readings, on_connection=None, poll_topics=None):
            self.on_connection = on_connection
            self.on_readings = on_readings
            self.start_completed = False
            self.stop_calls = 0
            self.stopped_after_start = False
            _FakeIotClient.instances.append(self)

        def start(self) -> None:
            if _FakeIotClient.start_started is not None:
                _FakeIotClient.start_started.set()
            if _FakeIotClient.start_gate is not None:
                _FakeIotClient.start_gate.wait(timeout=10)
            self.start_completed = True

        def stop(self) -> None:
            self.stop_calls += 1
            self.stopped_after_start = self.start_completed
            if _FakeIotClient.stop_started is not None:
                _FakeIotClient.stop_started.set()
            if _FakeIotClient.stop_gate is not None:
                _FakeIotClient.stop_gate.wait(timeout=10)
            if _FakeIotClient.stop_error is not None:
                raise _FakeIotClient.stop_error

        def poll_now(self) -> bool:
            return True

        def last_activity_age(self) -> float:
            return 0.0


    _pkg = types.ModuleType(_PKG)
    _pkg.__path__ = [str(_DIR)]
    sys.modules[_PKG] = _pkg
    _stub(f"{_PKG}.api", GoveeCloud=_FakeCloud, GoveeCreds=_FakeCreds)
    _stub(f"{_PKG}.iot", GoveeIotClient=_FakeIotClient)


    def _load(name: str):
        full = f"{_PKG}.{name}"
        spec = importlib.util.spec_from_file_location(full, _DIR / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[full] = module
        spec.loader.exec_module(module)
        return module


    const = _load("const")
    protocol = _load("protocol")
    runtime_module = _load("runtime")
finally:
    for _name, _original in _saved_modules.items():
        if _original is None:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _original



class _Hass:
    def __init__(self, loop) -> None:
        self.loop = loop
        self.data: dict = {}

    async def async_add_executor_job(self, func, *args):
        # A real thread, like HA's executor: cancelling the awaiting
        # task does not stop the worker.
        return await self.loop.run_in_executor(None, func, *args)


def _sensor_entry(device="S1", gw="GW", topic="GD/abc", sno=0):
    return {
        "sku": "H5059",
        "device": device,
        "deviceName": f"Sensor {device}",
        "deviceExt": {
            "deviceSettings": {
                "sno": sno,
                "battery": 90,
                "gatewayInfo": {"device": gw, "sku": "H5044", "topic": topic},
            }
        },
    }


def _gateway_entry(device="GW", sku="H5044", name="Hallway Gateway"):
    return {"sku": sku, "device": device, "deviceName": name}


def _reset_fakes(payload) -> None:
    _FakeCloud.device_list_payload = payload
    _FakeCloud.auth_gate = None
    _FakeCloud.auth_started = None
    _FakeIotClient.instances = []
    _FakeIotClient.start_gate = None
    _FakeIotClient.stop_error = None
    _FakeIotClient.stop_gate = None
    _FakeIotClient.stop_started = None
    _FakeIotClient.start_started = None


def _make_runtime(loop):
    return runtime_module.GoveeLeakRuntime(
        _Hass(loop), types.SimpleNamespace(entry_id="entry-1"), "e", "p"
    )


async def _wait_thread_event(event: threading.Event, timeout=5.0):
    await asyncio.wait_for(
        asyncio.get_running_loop().run_in_executor(None, event.wait, timeout),
        timeout + 1,
    )
    assert event.is_set()


# -- invalid discovery ----------------------------------------------------- #


def test_invalid_device_list_fails_setup_instead_of_empty_account():
    _reset_fakes({"status": 200})  # no devices key

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        try:
            await runtime.async_setup()
        except protocol.InvalidDeviceListError:
            pass
        else:  # pragma: no cover
            raise AssertionError("setup should reject the invalid response")
        assert runtime.states == {}
        assert _FakeIotClient.instances == []

    asyncio.run(_run())


def test_gateway_retained_when_last_sensor_unpaired():
    _reset_fakes(
        {
            "devices": [
                _gateway_entry(sku="H5043"),
                _sensor_entry(gw="", topic=""),
            ]
        }
    )

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        assert [g.device for g in runtime.gateways] == ["GW"]
        assert runtime.gateways[0].sku == "H5043"
        await runtime.async_shutdown()

    asyncio.run(_run())


# -- MQTT startup / reconnect races ---------------------------------------- #


def test_shutdown_waits_for_mqtt_startup_before_stop():
    """Cancelling the startup waiter must not orphan the worker.

    Shutdown has to retain and wait for startup, then stop the client
    that startup brought up -- not call stop() first and let start()
    finish afterwards with a live client.
    """
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        _FakeIotClient.start_gate = threading.Event()
        _FakeIotClient.start_started = threading.Event()
        runtime = _make_runtime(asyncio.get_running_loop())
        setup = asyncio.ensure_future(runtime.async_setup())
        try:
            await _wait_thread_event(_FakeIotClient.start_started)
            setup.cancel()
            try:
                await setup
            except asyncio.CancelledError:
                pass
            client = _FakeIotClient.instances[-1]
            shutdown = asyncio.ensure_future(runtime.async_shutdown())
            await asyncio.sleep(0.1)
            # Startup is still blocked in the executor; shutdown must
            # be waiting for it, not have stopped the client already.
            assert not shutdown.done()
            assert client.stop_calls == 0
        finally:
            _FakeIotClient.start_gate.set()
        await asyncio.wait_for(shutdown, 5)
        assert client.start_completed is True
        assert client.stop_calls == 1
        assert client.stopped_after_start is True

    asyncio.run(_run())


def test_inflight_reconnect_does_not_start_client_after_shutdown():
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        assert len(_FakeIotClient.instances) == 1

        # Reconnect blocks in re-authentication; unload meanwhile.
        _FakeCloud.auth_gate = threading.Event()
        _FakeCloud.auth_started = threading.Event()
        restart = asyncio.ensure_future(runtime._async_restart_iot(reauth=True))
        try:
            await _wait_thread_event(_FakeCloud.auth_started)
            await asyncio.wait_for(runtime.async_shutdown(), 5)
        finally:
            _FakeCloud.auth_gate.set()
        await asyncio.wait_for(restart, 5)
        # No new client was started after shutdown.
        assert len(_FakeIotClient.instances) == 1
        assert runtime._iot is None

    asyncio.run(_run())


# -- availability ---------------------------------------------------------- #


def test_unpaired_sensor_not_available_on_broker_connect():
    _reset_fakes(
        {
            "devices": [
                _gateway_entry(),
                _sensor_entry("S1", sno=0),
                _sensor_entry("S2", gw="", topic="", sno=1),
            ]
        }
    )

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        runtime._apply_connection(True)
        assert runtime.states["S1"].available is True
        # No gateway route: broker connectivity alone is not availability.
        assert runtime.states["S2"].available is False
        runtime._apply_connection(False)
        assert runtime.states["S1"].available is False
        await runtime.async_shutdown()
        runtime._apply_connection(True)
        assert runtime.states["S1"].available is False

    asyncio.run(_run())


def test_duplicate_route_and_missing_index_stay_unavailable():
    _reset_fakes(
        {
            "devices": [
                _gateway_entry(),
                _sensor_entry("S1", sno=0),
                _sensor_entry("S2", sno=0),  # duplicate gateway/index pair
                _sensor_entry("S3", sno=1),
            ]
        }
    )
    # S3 loses its sensor index in discovery.
    del _FakeCloud.device_list_payload["devices"][3]["deviceExt"][
        "deviceSettings"
    ]["sno"]

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        runtime._apply_connection(True)
        # Neither duplicate has a unique route; S3 has no usable index.
        assert runtime.states["S1"].available is False
        assert runtime.states["S2"].available is False
        assert runtime.states["S3"].available is False
        # Readings on the ambiguous route are not attributed to either.
        runtime._apply_readings(
            "GW", [protocol.SensorReading(sno=0, battery=50, leak=True)]
        )
        assert runtime.states["S1"].leak is None
        assert runtime.states["S2"].leak is None
        await runtime.async_shutdown()

    asyncio.run(_run())


def test_failed_stop_surfaces_instead_of_clean_unload():
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        _FakeIotClient.stop_error = RuntimeError("stop exploded")
        try:
            await runtime.async_shutdown()
        except RuntimeError as err:
            assert str(err) == "stop exploded"
        else:  # pragma: no cover
            raise AssertionError("shutdown should surface the stop failure")

    asyncio.run(_run())


def test_missing_model_record_still_protects_reported_id():
    _reset_fakes({"devices": [{"device": "S1"}]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        assert runtime.states == {}
        assert runtime.reported_device_ids == {"S1"}
        await runtime.async_shutdown()

    asyncio.run(_run())


def test_sensor_gateway_shared_id_rejected_in_discovery():
    _reset_fakes(
        {
            "devices": [
                _gateway_entry(device="S1"),
                _sensor_entry("S1", gw="S1", sno=0),
            ]
        }
    )

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        try:
            await runtime.async_setup()
        except protocol.InvalidDeviceListError:
            pass
        else:  # pragma: no cover
            raise AssertionError("overlapping sensor/gateway id should fail")
        assert _FakeIotClient.instances == []

    asyncio.run(_run())


def test_restart_stop_failure_marks_unavailable_and_recovers():
    """A stop() failure during restart must not strand stale readings.

    Cert cleanup can raise after disconnect; the replacement client
    must still start, sensors must not stay marked available on the
    last reading, and the next retry must recover.
    """
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        runtime._apply_connection(True)
        assert runtime.states["S1"].available is True
        runtime.states["S1"].leak = False

        _FakeIotClient.stop_error = RuntimeError("cert cleanup exploded")
        await runtime._async_restart_iot(reauth=False)
        # Replacement started despite the stop failure, and the stale
        # "dry" reading is no longer marked available/current.
        assert len(_FakeIotClient.instances) == 2
        assert runtime._iot is _FakeIotClient.instances[-1]
        assert runtime.states["S1"].available is False

        # Next retry recovers cleanly.
        _FakeIotClient.stop_error = None
        await runtime._async_restart_iot(reauth=False)
        assert len(_FakeIotClient.instances) == 3
        runtime._apply_connection(True)
        assert runtime.states["S1"].available is True
        await runtime.async_shutdown()

    asyncio.run(_run())


def test_cancelled_refresh_still_starts_replacement():
    """Cancelling the caller mid-stop must not leave monitoring offline."""
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        runtime._apply_connection(True)
        assert runtime.states["S1"].available is True

        _FakeIotClient.stop_gate = threading.Event()
        _FakeIotClient.stop_started = threading.Event()
        refresh = asyncio.ensure_future(runtime._async_restart_iot(reauth=False))
        assert await asyncio.to_thread(
            _FakeIotClient.stop_started.wait, 5
        )
        refresh.cancel()
        try:
            await refresh
        except asyncio.CancelledError:
            pass
        _FakeIotClient.stop_gate.set()

        # The retained restart finishes independently of the caller.
        for _ in range(100):
            if len(_FakeIotClient.instances) == 2:
                break
            await asyncio.sleep(0.02)
        assert len(_FakeIotClient.instances) == 2
        assert runtime._iot is _FakeIotClient.instances[-1]
        assert runtime.states["S1"].available is False
        await runtime.async_shutdown()

    asyncio.run(_run())


def test_retired_client_callbacks_are_ignored():
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        old_client = _FakeIotClient.instances[-1]
        runtime._apply_connection(True)
        assert runtime.states["S1"].available is True

        await runtime._async_restart_iot(reauth=False)
        new_client = _FakeIotClient.instances[-1]
        assert new_client is not old_client
        assert runtime.states["S1"].available is False

        # Queued callbacks from the retired client must not revive it.
        reading = protocol.SensorReading(sno=0, leak=True, battery=50)
        old_client.on_readings("GW", [reading])
        old_client.on_connection(True)
        await asyncio.sleep(0.05)
        assert runtime.states["S1"].available is False
        assert runtime.states["S1"].leak is None

        # The current client's callbacks still apply.
        new_client.on_connection(True)
        await asyncio.sleep(0.05)
        assert runtime.states["S1"].available is True
        new_client.on_readings("GW", [reading])
        await asyncio.sleep(0.05)
        assert runtime.states["S1"].leak is True
        await runtime.async_shutdown()

    asyncio.run(_run())


def test_concurrent_unload_propagates_restart_stop_failure():
    """Shutdown depending on an in-flight restart stop must not hide it."""
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()

        _FakeIotClient.stop_gate = threading.Event()
        _FakeIotClient.stop_started = threading.Event()
        _FakeIotClient.stop_error = RuntimeError("cert cleanup exploded")
        restart = asyncio.ensure_future(runtime._async_restart_iot(reauth=False))
        assert await asyncio.to_thread(
            _FakeIotClient.stop_started.wait, 5
        )
        shutdown = asyncio.ensure_future(runtime.async_shutdown())
        await asyncio.sleep(0.05)  # let shutdown set _closed and wait
        _FakeIotClient.stop_gate.set()

        try:
            await shutdown
        except RuntimeError as err:
            assert str(err) == "cert cleanup exploded"
        else:  # pragma: no cover
            raise AssertionError("shutdown should propagate the stop failure")
        await restart
        # Unloading skipped the replacement.
        assert len(_FakeIotClient.instances) == 1

    asyncio.run(_run())


def test_unload_during_replacement_startup_stops_once_and_propagates():
    """Shutdown solely owns stopping a replacement that was starting.

    Blocking replacement startup, starting unload, then releasing
    startup: stop() must run exactly once and its error must reach
    the shutdown caller (HA), not be consumed by the startup path.
    """
    _reset_fakes({"devices": [_gateway_entry(), _sensor_entry()]})

    async def _run():
        runtime = _make_runtime(asyncio.get_running_loop())
        await runtime.async_setup()
        assert len(_FakeIotClient.instances) == 1

        _FakeIotClient.start_gate = threading.Event()
        _FakeIotClient.start_started = threading.Event()
        restart = asyncio.ensure_future(runtime._async_restart_iot(reauth=False))
        assert await asyncio.to_thread(
            _FakeIotClient.start_started.wait, 5
        )
        assert len(_FakeIotClient.instances) == 2
        replacement = _FakeIotClient.instances[-1]

        # One-shot stop failure on the replacement.
        _FakeIotClient.stop_error = RuntimeError("replacement stop exploded")
        shutdown = asyncio.ensure_future(runtime.async_shutdown())
        await asyncio.sleep(0.05)  # unload begins while startup blocked
        _FakeIotClient.start_gate.set()

        try:
            await shutdown
        except RuntimeError as err:
            assert str(err) == "replacement stop exploded"
        else:  # pragma: no cover
            raise AssertionError("shutdown should propagate the stop failure")
        await restart
        assert replacement.stop_calls == 1
        assert runtime._iot is None

    asyncio.run(_run())
