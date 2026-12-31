"""Real GoveeIotClient stop() tests with paho stubbed out.

The runtime tests fake the whole client; these exercise the real
iot.py teardown so a loop_stop() failure cannot skip disconnect()
or be swallowed.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import tempfile
import types

_DIR = (
    pathlib.Path(__file__).resolve().parents[1]
    / "custom_components"
    / "govee_leak"
)
_PKG = "_govee_leak_iot_test"
_STUB_NAMES = [
    "paho",
    "paho.mqtt",
    "paho.mqtt.client",
    _PKG,
    f"{_PKG}.api",
    f"{_PKG}.const",
    f"{_PKG}.iot",
    f"{_PKG}.protocol",
]
_saved_modules = {name: sys.modules.get(name) for name in _STUB_NAMES}


class _FakeMqttClient:
    loop_stop_error: Exception | None = None
    disconnect_error: Exception | None = None
    instances: list = []

    def __init__(self, callback_api_version=None, client_id=None) -> None:
        self.calls: list[str] = []
        self.tls_context = None
        _FakeMqttClient.instances.append(self)

    def tls_set_context(self, ctx) -> None:
        self.tls_context = ctx

    def connect_async(self, endpoint, port, keepalive=60) -> None:
        self.calls.append("connect_async")

    def loop_start(self) -> None:
        self.calls.append("loop_start")

    def loop_stop(self) -> None:
        self.calls.append("loop_stop")
        if _FakeMqttClient.loop_stop_error is not None:
            raise _FakeMqttClient.loop_stop_error

    def disconnect(self) -> None:
        self.calls.append("disconnect")
        if _FakeMqttClient.disconnect_error is not None:
            raise _FakeMqttClient.disconnect_error

    def subscribe(self, topic, qos=0) -> None:
        self.calls.append("subscribe")

    def publish(self, topic, payload, qos=0) -> None:
        self.calls.append("publish")


def _stub(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


try:
    _paho = _stub("paho")
    _mqtt_pkg = _stub("paho.mqtt")
    _mqtt_client = _stub(
        "paho.mqtt.client",
        Client=_FakeMqttClient,
        CallbackAPIVersion=types.SimpleNamespace(VERSION1=1),
    )
    _paho.mqtt = _mqtt_pkg
    _mqtt_pkg.client = _mqtt_client

    _pkg = types.ModuleType(_PKG)
    _pkg.__path__ = [str(_DIR)]
    sys.modules[_PKG] = _pkg
    _stub(f"{_PKG}.api", GoveeCreds=object)

    def _load(name: str):
        full = f"{_PKG}.{name}"
        spec = importlib.util.spec_from_file_location(full, _DIR / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[full] = module
        spec.loader.exec_module(module)
        return module

    const = _load("const")
    protocol = _load("protocol")
    iot = _load("iot")
finally:
    for _name, _original in _saved_modules.items():
        if _original is None:
            sys.modules.pop(_name, None)
        else:
            sys.modules[_name] = _original


class _Creds:
    topic = "account/topic"
    endpoint = "broker.example"
    cert_pem = b"cert"
    key_pem = b"key"
    mqtt_client_id = "AP/1/test"


def _started_client():
    _FakeMqttClient.loop_stop_error = None
    _FakeMqttClient.disconnect_error = None
    _FakeMqttClient.instances = []
    client = iot.GoveeIotClient(_Creds(), on_readings=lambda *args: None)
    # Avoid real TLS/cert parsing; stop() behavior is under test.
    client._tls_context = lambda: object()
    client.start()
    return client, _FakeMqttClient.instances[-1]


def test_stop_attempts_disconnect_when_loop_stop_raises():
    client, mqtt_client = _started_client()
    _FakeMqttClient.loop_stop_error = RuntimeError("loop_stop exploded")
    try:
        client.stop()
    except RuntimeError as err:
        assert str(err) == "loop_stop exploded"
    else:  # pragma: no cover
        raise AssertionError("stop() should surface the loop_stop failure")
    assert mqtt_client.calls[-2:] == ["loop_stop", "disconnect"]


def test_stop_attempts_both_and_surfaces_first_failure():
    client, mqtt_client = _started_client()
    _FakeMqttClient.loop_stop_error = RuntimeError("loop_stop exploded")
    _FakeMqttClient.disconnect_error = RuntimeError("disconnect exploded")
    try:
        client.stop()
    except RuntimeError as err:
        assert str(err) == "loop_stop exploded"
    else:  # pragma: no cover
        raise AssertionError("stop() should surface a failure")
    assert mqtt_client.calls[-2:] == ["loop_stop", "disconnect"]


def test_stop_disconnect_failure_surfaces():
    client, mqtt_client = _started_client()
    _FakeMqttClient.disconnect_error = RuntimeError("disconnect exploded")
    try:
        client.stop()
    except RuntimeError as err:
        assert str(err) == "disconnect exploded"
    else:  # pragma: no cover
        raise AssertionError("stop() should surface the disconnect failure")
    assert mqtt_client.calls[-2:] == ["loop_stop", "disconnect"]


def test_stop_clean_and_cert_cleanup_even_on_failure():
    client, mqtt_client = _started_client()
    with tempfile.NamedTemporaryFile(delete=False) as cert:
        cert.write(b"cert")
    client._cert_file = cert.name
    _FakeMqttClient.loop_stop_error = RuntimeError("loop_stop exploded")
    try:
        client.stop()
    except RuntimeError:
        pass
    assert not os.path.exists(cert.name)

    client, mqtt_client = _started_client()
    client.stop()  # clean stop does not raise
    assert mqtt_client.calls[-2:] == ["loop_stop", "disconnect"]
    client.stop()  # idempotent
