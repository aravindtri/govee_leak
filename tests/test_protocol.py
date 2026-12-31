"""Unit tests for the Govee frame/device-list decoder.

These load ``const.py`` and ``protocol.py`` in isolation (without importing the
integration's ``__init__``, which pulls in Home Assistant) so they run under a
plain ``pytest`` with no HA install. The pure-Python protocol layer is the part
most worth covering: a regression here means leaks are silently mis-decoded.
"""
from __future__ import annotations

import base64
import importlib.util
import pathlib
import sys
import types

_DIR = (
    pathlib.Path(__file__).resolve().parents[1]
    / "custom_components"
    / "govee_leak"
)


def _load_protocol():
    """Load protocol.py with its relative ``from .const import`` satisfied.

    sys.modules is restored afterwards so the stub package cannot leak
    into other test files.
    """
    pkg_name = "_govee_leak_under_test"
    names = [pkg_name, f"{pkg_name}.const", f"{pkg_name}.protocol"]
    saved = {name: sys.modules.get(name) for name in names}
    try:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(_DIR)]
        sys.modules[pkg_name] = pkg
        for mod in ("const", "protocol"):
            full = f"{pkg_name}.{mod}"
            spec = importlib.util.spec_from_file_location(full, _DIR / f"{mod}.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[full] = module
            spec.loader.exec_module(module)
        return sys.modules[f"{pkg_name}.protocol"]
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


protocol = _load_protocol()


def make_frame(
    sno: int,
    battery: int,
    leak: bool,
    *,
    b0: int = 0xAA,
    b1: int = 0x04,
    b3: int = 0x02,
) -> str:
    """Build a base64-encoded 20-byte sensor frame for tests."""
    b = bytearray(20)
    b[0] = b0
    b[1] = b1
    b[2] = sno
    b[3] = b3
    b[5] = battery
    b[16] = 0x01 if leak else 0x00
    checksum = 0
    for i in range(19):
        checksum ^= b[i]
    b[19] = checksum
    return base64.b64encode(bytes(b)).decode()


# -- decode_frame --------------------------------------------------------- #


def test_decode_frame_wet():
    r = protocol.decode_frame(make_frame(3, 87, True))
    assert r is not None
    assert r.sno == 3
    assert r.battery == 87
    assert r.leak is True


def test_decode_frame_dry():
    r = protocol.decode_frame(make_frame(0, 100, False))
    assert r is not None
    assert r.sno == 0
    assert r.leak is False


def test_decode_frame_async_event_b0():
    # 0xEE async-event frames are valid too.
    r = protocol.decode_frame(make_frame(5, 50, True, b0=0xEE, b1=0x34))
    assert r is not None
    assert r.leak is True


def test_decode_frame_rejects_wrong_length():
    short = base64.b64encode(bytes(10)).decode()
    assert protocol.decode_frame(short) is None


def test_decode_frame_rejects_bad_b0():
    assert protocol.decode_frame(make_frame(1, 50, True, b0=0x12)) is None


def test_decode_frame_rejects_non_data_command():
    # b1 == 0x35 (alarm-notify) is not a data frame.
    assert protocol.decode_frame(make_frame(1, 50, True, b1=0x35)) is None


def test_decode_frame_rejects_non_per_sensor():
    assert protocol.decode_frame(make_frame(1, 50, True, b3=0x00)) is None


def test_decode_frame_rejects_garbage():
    assert protocol.decode_frame("not base64 @@@") is None


# -- readings_from_message ------------------------------------------------ #


def test_readings_from_message_gateway():
    msg = {
        "sku": "H5044",
        "device": "GW-MAC",
        "op": {"command": [make_frame(2, 80, True), make_frame(4, 75, False)]},
    }
    result = protocol.readings_from_message(msg)
    assert result is not None
    gateway, readings = result
    assert gateway == "GW-MAC"
    assert [r.sno for r in readings] == [2, 4]
    assert readings[0].leak is True
    assert readings[1].leak is False


def test_readings_from_message_skips_non_gateway_sku():
    msg = {"sku": "H5059", "device": "x", "op": {"command": [make_frame(1, 50, True)]}}
    assert protocol.readings_from_message(msg) is None


def test_readings_from_message_no_decodable_frames():
    msg = {"sku": "H5044", "device": "x", "op": {"command": ["garbage"]}}
    assert protocol.readings_from_message(msg) is None


def test_readings_from_message_missing_op():
    assert protocol.readings_from_message({"sku": "H5044", "device": "x"}) is None


# -- parse_leak_sensors --------------------------------------------------- #


def _device(device_id, name, sno, gw="GW", topic="GD/abc", battery=90):
    return {
        "sku": "H5059",
        "device": device_id,
        "deviceName": name,
        "deviceExt": {
            "deviceSettings": {
                "sno": sno,
                "battery": battery,
                "gatewayInfo": {"device": gw, "sku": "H5044", "topic": topic},
            }
        },
    }


def test_parse_leak_sensors_basic():
    sensors = protocol.parse_leak_sensors(
        {"devices": [_device("AA:BB", "Kitchen", 0)]}
    )
    assert len(sensors) == 1
    s = sensors[0]
    assert s.device == "AA:BB"
    assert s.name == "Kitchen"
    assert s.sno == 0
    assert s.gateway_device == "GW"
    assert s.gateway_topic == "GD/abc"
    assert s.battery == 90


def test_parse_leak_sensors_skips_non_leak_sku():
    devices = {"devices": [{"sku": "H5044", "device": "GW", "deviceExt": {}}]}
    assert protocol.parse_leak_sensors(devices) == []


def test_parse_leak_sensors_expands_json_string_settings():
    import json

    dev = _device("CC:DD", "Basement", 7)
    # Some accounts return deviceSettings as a JSON string.
    dev["deviceExt"]["deviceSettings"] = json.dumps(
        dev["deviceExt"]["deviceSettings"]
    )
    sensors = protocol.parse_leak_sensors({"devices": [dev]})
    assert len(sensors) == 1
    assert sensors[0].sno == 7
    assert sensors[0].name == "Basement"


def test_parse_leak_sensors_falls_back_to_generated_name():
    dev = _device("11:22:33:44:55", None, 1)
    dev["deviceName"] = None
    sensors = protocol.parse_leak_sensors({"devices": [dev]})
    assert sensors[0].name == "Govee Leak 44:55"


# -- gateway devices (via_device_id migration) ---------------------------- #


def test_parse_leak_sensors_captures_gateway_name():
    devices = {
        "devices": [
            _device("AA:BB", "Kitchen", 0),
            {"sku": "H5044", "device": "GW", "deviceName": "Hallway Gateway"},
        ]
    }
    sensors = protocol.parse_leak_sensors(devices)
    assert sensors[0].gateway_name == "Hallway Gateway"


def test_parse_gateways_dedupes_and_skips_missing():
    sensors = protocol.parse_leak_sensors(
        {
            "devices": [
                _device("AA:BB", "Kitchen", 0),
                _device("CC:DD", "Basement", 1),
                _device("EE:FF", "Garage", 2, gw="", topic=""),
                {"sku": "H5044", "device": "GW", "deviceName": "Hallway Gateway"},
            ]
        }
    )
    gateways = protocol.parse_gateways(sensors)
    assert len(gateways) == 1
    assert gateways[0].device == "GW"
    assert gateways[0].sku == "H5044"
    assert gateways[0].name == "Hallway Gateway"


def test_parse_gateways_unknown_name_stays_empty_until_registration():
    sensors = protocol.parse_leak_sensors(
        {
            "devices": [
                _device("AA:BB", "Kitchen", 0, gw="GW-ONE-12345"),
                _device("CC:DD", "Basement", 1, gw="GW-TWO-67890"),
            ]
        }
    )
    gateways = protocol.parse_gateways(sensors)
    assert [g.device for g in gateways] == ["GW-ONE-12345", "GW-TWO-67890"]
    # No generated fallback yet: that is applied at registration, after
    # merging, so real names are never mistaken for generated ones.
    assert gateways[0].name == ""
    assert gateways[1].name == ""


def test_no_deprecated_via_device_parameter():
    # HA removes the identifier-tuple via_device parameter in 2027.8;
    # entities must link with via_device_id instead (issue #1).
    for path in _DIR.glob("*.py"):
        source = path.read_text()
        assert "via_device=" not in source, path.name
        assert '"via_device"' not in source, path.name
    assert "via_device_id" in (_DIR / "entity.py").read_text()


# -- invalid device-list responses ---------------------------------------- #


def _assert_invalid(device_list):
    try:
        protocol.parse_leak_sensors(device_list)
    except protocol.InvalidDeviceListError:
        return
    raise AssertionError(f"expected InvalidDeviceListError for {device_list!r}")


def test_missing_devices_key_is_invalid_not_empty_account():
    # A response missing `devices` must not look like an empty account:
    # every registered device would become eligible for manual deletion.
    _assert_invalid({})
    _assert_invalid({"status": 200})
    _assert_invalid({"devices": None})
    _assert_invalid({"devices": {}})
    _assert_invalid({"devices": ["not-a-device"]})
    _assert_invalid({"status": 500, "devices": []})
    _assert_invalid(None)
    _assert_invalid([])


def test_confirmed_empty_device_list_is_valid():
    assert protocol.parse_leak_sensors({"devices": []}) == []
    assert protocol.parse_gateways_from_device_list({"devices": []}) == []


def test_leak_sensor_without_device_id_is_invalid():
    dev = _device("AA:BB", "Kitchen", 0)
    dev["device"] = None
    _assert_invalid({"devices": [dev]})


# -- gateway retention ----------------------------------------------------- #


def test_gateway_retained_when_last_sensor_unpaired():
    # The gateway is still listed by Govee even though no leak sensor
    # references it any more; it stays discovered, with its model.
    devices = {
        "devices": [
            {"sku": "H5043", "device": "GW", "deviceName": "Hallway Gateway"},
            _device("AA:BB", "Kitchen", 0, gw="", topic=""),
        ]
    }
    gateways = protocol.parse_gateways_from_device_list(devices)
    assert len(gateways) == 1
    assert gateways[0].device == "GW"
    assert gateways[0].sku == "H5043"
    assert gateways[0].name == "Hallway Gateway"


def test_gateway_model_from_gateway_record_when_sensor_omits_it():
    dev = _device("AA:BB", "Kitchen", 0)
    dev["deviceExt"]["deviceSettings"]["gatewayInfo"]["sku"] = ""
    devices = {
        "devices": [
            dev,
            {"sku": "H5043", "device": "GW", "deviceName": "Hallway Gateway"},
        ]
    }
    sensors = protocol.parse_leak_sensors(devices)
    assert sensors[0].gateway_sku == "H5043"
    merged = protocol.merge_gateways(
        protocol.parse_gateways_from_device_list(devices),
        protocol.parse_gateways(sensors),
    )
    assert len(merged) == 1
    assert merged[0].sku == "H5043"
    assert merged[0].name == "Hallway Gateway"


def test_gateway_record_without_id_is_invalid_not_empty():
    _assert_invalid({"devices": [{"sku": "H5044"}]})
    _assert_invalid({"devices": [{"sku": "H5044", "device": None}]})
    _assert_invalid({"devices": [{"sku": "H5043", "device": ""}]})
    # Other Govee devices on the account are ignored, malformed or not.
    assert protocol.parse_leak_sensors({"devices": [{"sku": "H6008"}]}) == []


def test_null_or_empty_sensor_settings_are_invalid():
    for settings in (None, [], {}, "null", "[]"):
        dev = _device("AA:BB", "Kitchen", 0)
        dev["deviceExt"]["deviceSettings"] = settings
        _assert_invalid({"devices": [dev]})
    dev = _device("AA:BB", "Kitchen", 0)
    del dev["deviceExt"]
    _assert_invalid({"devices": [dev]})


def test_duplicate_sensor_entry_is_invalid():
    _assert_invalid(
        {"devices": [_device("AA:BB", "Kitchen", 0), _device("AA:BB", "Copy", 1)]}
    )


def test_missing_or_invalid_sno_parses_as_unusable():
    for sno in (None, "x", 1.5, True):
        dev = _device("AA:BB", "Kitchen", 0)
        dev["deviceExt"]["deviceSettings"]["sno"] = sno
        sensors = protocol.parse_leak_sensors({"devices": [dev]})
        # Still discovered (not deletable), but with no usable route.
        assert sensors[0].sno == -1
    dev = _device("AA:BB", "Kitchen", 0)
    del dev["deviceExt"]["deviceSettings"]["sno"]
    assert protocol.parse_leak_sensors({"devices": [dev]})[0].sno == -1


def test_gateway_real_name_survives_merging():
    # A user name that looks like the generated fallback must not be
    # replaced by a generated id during merging.
    devices = {
        "devices": [
            _device("AA:BB", "Kitchen", 0),
            {"sku": "H5044", "device": "GW", "deviceName": "Govee Gateway Kitchen"},
        ]
    }
    sensors = protocol.parse_leak_sensors(devices)
    merged = protocol.merge_gateways(
        protocol.parse_gateways(sensors),
        protocol.parse_gateways_from_device_list(devices),
    )
    assert merged[0].name == "Govee Gateway Kitchen"
    merged_reverse = protocol.merge_gateways(
        protocol.parse_gateways_from_device_list(devices),
        protocol.parse_gateways(sensors),
    )
    assert merged_reverse[0].name == "Govee Gateway Kitchen"


def test_reported_device_ids_ignore_model_filtering():
    devices = {
        "devices": [
            {"device": "S1"},  # model missing: still reported
            {"sku": "H6008", "device": "LIGHT1"},
            {"sku": "H5044", "device": "GW"},
            {"sku": "H5059"},  # no id: nothing to protect
        ]
    }
    assert protocol.parse_reported_device_ids(devices) == {"S1", "LIGHT1", "GW"}


def test_sensor_gateway_id_overlap_rejected():
    sensors = protocol.parse_leak_sensors(
        {"devices": [_device("S1", "Kitchen", 0, gw="S1")]}
    )
    try:
        protocol.validate_sensor_gateway_overlap(
            sensors, protocol.parse_gateways(sensors)
        )
    except protocol.InvalidDeviceListError:
        pass
    else:  # pragma: no cover
        raise AssertionError("self-referencing sensor id should be rejected")


def test_row_with_neither_id_nor_model_is_invalid():
    _assert_invalid({"devices": [{}]})
    _assert_invalid({"devices": [{"deviceName": "Mystery"}]})
    _assert_invalid({"devices": [{"device": "", "sku": None}]})
    # Genuine empty list and id-only / model-only rows remain valid.
    assert protocol.parse_leak_sensors({"devices": []}) == []
    assert protocol.parse_reported_device_ids(
        {"devices": [{"device": "S1"}, {"sku": "H6008"}]}
    ) == {"S1"}
