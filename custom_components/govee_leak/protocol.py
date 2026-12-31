"""Govee H5044-gateway / H5059-leak-sensor frame + device-list decoding.

20-byte frame (confirmed against live capture):
  b0  0xaa polled status, 0xee async event
  b1  0x04 full status dump, 0x34 leak data event, 0x35 alarm-notify (skip)
  b2  sub-device index == deviceSettings.sno (0..9)
  b3  0x02 when this is a per-sensor data frame
  b5  battery percent
  b13 leak state (older firmware only; unreliable, part of a rolling counter)
  b16 leak state mirror: 0x01 wet, 0x00 dry (reliable across firmware versions)
  b19 XOR checksum of bytes 0..18
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass

from .const import GATEWAY_SKUS, LEAK_SKU

DATA_FRAME_CMDS = {0x04, 0x34}


@dataclass
class SensorReading:
    """A decoded per-sensor data frame."""

    sno: int
    battery: int | None
    leak: bool | None


def decode_frame(b64: str) -> SensorReading | None:
    """Return a SensorReading for per-sensor data frames, else None."""
    try:
        b = base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        return None
    if len(b) != 20 or b[0] not in (0xAA, 0xEE) or b[1] not in DATA_FRAME_CMDS:
        return None
    if b[3] != 0x02:
        return None
    # b16 is the reliable leak mirror; b13 only matches on older firmware.
    return SensorReading(sno=b[2], battery=b[5], leak=bool(b[16]))


def readings_from_message(msg: dict) -> tuple[str, list[SensorReading]] | None:
    """Return (gateway_device, [SensorReading,...]) from an account-topic message."""
    if msg.get("sku") not in GATEWAY_SKUS:
        return None
    gateway = msg.get("device")
    commands = (msg.get("op") or {}).get("command") or []
    if not gateway or not isinstance(commands, list):
        return None
    readings = [r for c in commands if (r := decode_frame(c)) is not None]
    if not readings:
        return None
    return gateway, readings


@dataclass
class LeakSensor:
    """A physical H5059 leak sensor discovered from the account device list."""

    device: str
    name: str
    sno: int
    gateway_device: str
    gateway_sku: str
    gateway_topic: str
    battery: int | None
    gateway_name: str = ""


@dataclass
class Gateway:
    """A physical gateway (H5044/H5043) that leak sensors report through."""

    device: str
    sku: str
    name: str


class InvalidDeviceListError(ValueError):
    """The device-list response is malformed or incomplete.

    Raised instead of treating a bad response as an empty account: an
    apparently-empty discovery would make every previously registered
    device eligible for manual deletion (which also removes its
    entities), so setup must fail and retry instead.
    """


def validate_device_list(device_list) -> list[dict]:
    """Return the device entries, rejecting malformed responses.

    A confirmed empty account is ``{"devices": []}``. Anything else --
    a non-dict payload, a missing/non-list ``devices`` key, non-dict
    entries, or an error status -- is invalid, not empty.
    """
    if not isinstance(device_list, dict):
        raise InvalidDeviceListError(
            f"device list response is not an object: {type(device_list).__name__}"
        )
    status = device_list.get("status")
    if status not in (None, 200):
        raise InvalidDeviceListError(
            f"device list failed (status {status}): {device_list.get('message')}"
        )
    devices = device_list.get("devices")
    if not isinstance(devices, list):
        raise InvalidDeviceListError("device list response has no 'devices' list")
    if not all(isinstance(d, dict) for d in devices):
        raise InvalidDeviceListError("device list contains non-object entries")
    for d in devices:
        if not (
            (isinstance(d.get("device"), str) and d["device"])
            or (isinstance(d.get("sku"), str) and d["sku"])
        ):
            # A row with neither an id nor a model is malformed, not an
            # empty account: accepting it would make previously
            # registered devices eligible for manual deletion.
            raise InvalidDeviceListError(
                "device list entry has neither a device id nor a model"
            )
    return devices


def _gateway_name(name) -> str:
    """User-given gateway name, or "" when unknown.

    The generated fallback is applied only when the HA device is
    registered, after all sources have merged -- generating it earlier
    would make a real name like "Govee Gateway Kitchen" indistinguishable
    from a fallback and let merging replace it.
    """
    return name if isinstance(name, str) else ""


def parse_gateways(sensors) -> list[Gateway]:
    """Dedupe the gateways referenced by leak sensors, in first-seen order.

    Sensors without gateway info are skipped. A gateway's sku/name are
    filled from the first sensor that carries them; the name stays ""
    when unknown (the fallback is generated at registration time).
    """
    gateways: dict[str, Gateway] = {}
    for sensor in sensors:
        device = sensor.gateway_device
        if not device:
            continue
        gateway = gateways.get(device)
        if gateway is None:
            gateway = Gateway(
                device=device,
                sku=sensor.gateway_sku or "",
                name=_gateway_name(sensor.gateway_name),
            )
            gateways[device] = gateway
            continue
        if not gateway.sku and sensor.gateway_sku:
            gateway.sku = sensor.gateway_sku
        if sensor.gateway_name and not gateway.name:
            gateway.name = sensor.gateway_name
    return list(gateways.values())


def parse_gateways_from_device_list(device_list: dict) -> list[Gateway]:
    """Extract every gateway the account lists, sensor or no sensor.

    A gateway whose last leak sensor was unpaired is still a real device
    on the account: it must stay registered (and not become deletable),
    and its own record carries the model SKU even when no sensor's
    gatewayInfo does.
    """
    gateways: dict[str, Gateway] = {}
    for d in validate_device_list(device_list):
        if d.get("sku") not in GATEWAY_SKUS:
            continue
        device = d.get("device")
        if not isinstance(device, str) or not device:
            # A gateway record without an id is malformed discovery, not
            # an empty account: skipping it would make the registered
            # gateway deletable.
            raise InvalidDeviceListError("gateway entry has no device id")
        gateway = gateways.get(device)
        if gateway is None:
            gateways[device] = Gateway(
                device=device,
                sku=d.get("sku") or "",
                name=_gateway_name(d.get("deviceName")),
            )
            continue
        if not gateway.sku and d.get("sku"):
            gateway.sku = d["sku"]
        if d.get("deviceName") and not gateway.name:
            gateway.name = d["deviceName"]
    return list(gateways.values())


def merge_gateways(*gateway_lists) -> list[Gateway]:
    """Merge gateway lists by device id, filling missing sku/name."""
    merged: dict[str, Gateway] = {}
    for gateways in gateway_lists:
        for gateway in gateways:
            existing = merged.get(gateway.device)
            if existing is None:
                merged[gateway.device] = Gateway(
                    device=gateway.device, sku=gateway.sku, name=gateway.name
                )
                continue
            if not existing.sku and gateway.sku:
                existing.sku = gateway.sku
            if gateway.name and not existing.name:
                existing.name = gateway.name
    return list(merged.values())


def _expand(o):
    return json.loads(o) if isinstance(o, str) else o


def parse_leak_sensors(device_list: dict) -> list[LeakSensor]:
    """Extract H5059 leak sensors from the device-list response.

    Raises InvalidDeviceListError for a malformed response rather than
    returning an empty list that looks like an empty account.
    """
    devices = validate_device_list(device_list)
    # The gateway itself is also a device-list entry; keep its user-given
    # name and model so the HA gateway device matches the Govee app even
    # when a sensor's gatewayInfo omits them.
    gateways_by_device = {
        g.device: g for g in parse_gateways_from_device_list(device_list)
    }
    out: list[LeakSensor] = []
    seen_devices: set = set()
    for d in devices:
        if d.get("sku") != LEAK_SKU:
            continue
        device = d.get("device")
        if not isinstance(device, str) or not device:
            raise InvalidDeviceListError("leak sensor entry has no device id")
        if device in seen_devices:
            raise InvalidDeviceListError(
                f"duplicate leak sensor entry for {device}"
            )
        seen_devices.add(device)
        try:
            ds = _expand(d["deviceExt"]["deviceSettings"])
        except (KeyError, TypeError, ValueError) as err:
            raise InvalidDeviceListError(
                f"leak sensor {device} has no readable deviceSettings"
            ) from err
        if not isinstance(ds, dict) or not ds:
            # Null / empty-array / empty settings are malformed, not an
            # unpaired sensor: treating them as {} would clear the
            # sensor's existing gateway link on reload.
            raise InvalidDeviceListError(
                f"leak sensor {device} has invalid deviceSettings"
            )
        gi = ds.get("gatewayInfo")
        if gi is None:
            gi = {}
        if not isinstance(gi, dict):
            raise InvalidDeviceListError(
                f"leak sensor {device} has invalid gatewayInfo"
            )
        for field in ("device", "sku", "topic"):
            if gi.get(field) is not None and not isinstance(gi.get(field), str):
                raise InvalidDeviceListError(
                    f"leak sensor {device} has invalid gatewayInfo.{field}"
                )
        gateway = gateways_by_device.get(gi.get("device"))
        out.append(
            LeakSensor(
                device=device,
                name=d.get("deviceName") or f"Govee Leak {device[-5:]}",
                sno=_parse_sno(ds.get("sno")),
                gateway_device=gi.get("device", "") or "",
                gateway_sku=gi.get("sku", "") or (gateway.sku if gateway else ""),
                gateway_topic=gi.get("topic", "") or "",
                battery=ds.get("battery"),
                gateway_name=gateway.name if gateway else "",
            )
        )
    return out


def _parse_sno(sno) -> int:
    """Sensor index from deviceSettings; -1 when missing/invalid.

    -1 never matches an incoming frame, and availability requires a
    valid index, so such a sensor stays registered but unavailable
    instead of looking live with no usable route.
    """
    if isinstance(sno, bool):
        return -1
    if isinstance(sno, int):
        return sno
    if isinstance(sno, str) and sno.strip().isdigit():
        return int(sno.strip())
    return -1


def parse_reported_device_ids(device_list: dict) -> set[str]:
    """Every device id the account reports, regardless of model.

    Model filtering decides what becomes a sensor/gateway; it must not
    decide what is protected from manual deletion. A record that loses
    its sku (``{"device": "S1"}``) is still reported by Govee, so the
    previously registered device must not become deletable.
    """
    return {
        d["device"]
        for d in validate_device_list(device_list)
        if isinstance(d.get("device"), str) and d["device"]
    }


def validate_sensor_gateway_overlap(sensors, gateways) -> None:
    """Reject discovery where a sensor and a gateway share an id.

    HA rejects the resulting self-link (via_device_id pointing at the
    sensor's own device) and skips the entity, while the platform
    still reports initialized -- so this must fail discovery instead.
    """
    sensor_ids = {sensor.device for sensor in sensors}
    gateway_ids = {gateway.device for gateway in gateways}
    gateway_ids.update(
        sensor.gateway_device for sensor in sensors if sensor.gateway_device
    )
    overlap = sensor_ids & gateway_ids
    if overlap:
        raise InvalidDeviceListError(
            f"sensor and gateway share device id(s): {sorted(overlap)}"
        )
