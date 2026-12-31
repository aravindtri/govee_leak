"""Runtime state holder for the GoveeLife Water Leak integration."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval

from .api import GoveeCloud, GoveeCreds
from .const import SIGNAL_AVAILABILITY, SIGNAL_UPDATE
from .iot import GoveeIotClient
from .protocol import (
    Gateway,
    LeakSensor,
    SensorReading,
    merge_gateways,
    parse_gateways,
    parse_gateways_from_device_list,
    parse_leak_sensors,
    parse_reported_device_ids,
    validate_sensor_gateway_overlap,
)

_LOGGER = logging.getLogger(__name__)

# Govee's IoT cert/token are refreshed periodically by the app; re-auth daily
# so a stale cert can't silently kill the stream.
REAUTH_INTERVAL = timedelta(hours=12)

# Watchdog: how often to check the stream and send a liveness poll.
WATCHDOG_INTERVAL = timedelta(minutes=5)
# If no inbound traffic for this long (even our own polls go unanswered) the
# socket is considered dead and we force a full reconnect.
STALE_AFTER = timedelta(minutes=15)


@dataclass
class SensorState:
    """Latest known state for one leak sensor."""

    sensor: LeakSensor
    leak: bool | None = None
    battery: int | None = None
    available: bool = False


@dataclass
class _SensorData:
    sensors: list[LeakSensor] = field(default_factory=list)


class GoveeLeakRuntime:
    """Owns the cloud auth, device list, and live IoT stream for one entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        email: str,
        password: str,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self._cloud = GoveeCloud(email, password)
        self._iot: GoveeIotClient | None = None
        self._creds: GoveeCreds | None = None
        # Set by async_shutdown. Checked after every await in setup and
        # restart so an in-flight reconnect cannot start a new client
        # after the entry has unloaded.
        self._closed = False
        # Retained MQTT startup task: cancelling the waiter does not stop
        # the executor worker, so shutdown must wait for startup to
        # finish before calling stop().
        self._iot_start_task: asyncio.Task | None = None
        # Same for a restart's stop of the old client, so shutdown can
        # wait for it even if the restart waiter was cancelled.
        self._iot_stop_task: asyncio.Task | None = None
        # Retained restart tasks: cancelling the caller (a manual
        # refresh, say) must not skip the replacement client and leave
        # monitoring offline. A restart finishes independently unless
        # the entry is unloading (async_shutdown sets _closed, and the
        # restart checks it before starting a replacement).
        self._restart_tasks: set[asyncio.Task] = set()
        # Callback generation: each client gets one, retiring a client
        # invalidates it, so queued readings/connection callbacks from
        # a retired client cannot make sensors appear live again.
        self._iot_generation = 0
        # A stop failure from a restart that shutdown depended on
        # (unloading skipped the replacement): shutdown propagates it
        # instead of reporting a clean unload.
        self._shutdown_stop_error: Exception | None = None
        # Serializes watchdog/reauth/manual restarts so two cannot
        # interleave stop/start and orphan a client.
        self._restart_lock = asyncio.Lock()
        self._cancel_reauth = None
        self._cancel_watchdog = None
        # device id -> SensorState
        self.states: dict[str, SensorState] = {}
        # Every gateway the account lists, including ones whose last
        # leak sensor was unpaired. Registered as HA devices and kept
        # out of manual deletion while the account still reports them.
        self.gateways: list[Gateway] = []
        # Every device id the account reports, model or no model.
        # Protected from manual deletion independently of filtering.
        self.reported_device_ids: set[str] = set()
        # Govee gateway device id -> HA device registry id. Filled by
        # async_setup_entry (gateway devices are registered before the
        # platforms load) so entities can link with via_device_id.
        self.gateway_device_ids: dict[str, str] = {}
        # (gateway_device, sno) -> device id, for unambiguous routes only
        self._route: dict[tuple[str, int], str] = {}
        # Routes claimed by more than one sensor: readings on them cannot
        # be attributed, so neither sensor is available through them.
        self._ambiguous_routes: set[tuple[str, int]] = set()
        # Platform domains whose async_setup_entry ran to completion.
        # HA can return normally from forwarding even when a platform
        # failed to start, so setup verifies these before succeeding.
        self.platforms_initialized: set[str] = set()

    @property
    def sensors(self) -> list[LeakSensor]:
        return [s.sensor for s in self.states.values()]

    async def async_setup(self) -> None:
        """Authenticate, load devices, and start the IoT stream."""
        creds = await self.hass.async_add_executor_job(self._cloud.authenticate, None)
        self._creds = creds
        device_list = await self.hass.async_add_executor_job(
            self._cloud.device_list, creds.token
        )
        # parse_leak_sensors rejects a malformed/incomplete response
        # instead of looking like an empty account.
        sensors = parse_leak_sensors(device_list)
        self.gateways = merge_gateways(
            parse_gateways_from_device_list(device_list),
            parse_gateways(sensors),
        )
        validate_sensor_gateway_overlap(sensors, self.gateways)
        self.reported_device_ids = parse_reported_device_ids(device_list)
        for sensor in sensors:
            self.states[sensor.device] = SensorState(
                sensor=sensor, battery=sensor.battery
            )
            route = (sensor.gateway_device, sensor.sno)
            if not sensor.gateway_device or not 0 <= sensor.sno <= 255:
                continue
            if route in self._route or route in self._ambiguous_routes:
                # Duplicate gateway/index pair: neither sensor has a
                # unique route, and readings must not be attributed to
                # whichever happened to be parsed last.
                self._route.pop(route, None)
                self._ambiguous_routes.add(route)
                _LOGGER.warning(
                    "Duplicate Govee sensor route gateway=%s sno=%s; "
                    "both sensors will be unavailable",
                    *route,
                )
            else:
                self._route[route] = sensor.device

        _LOGGER.info(
            "Discovered %d Govee leak sensors on %d gateways",
            len(self.states),
            len(self.gateways),
        )
        await self._async_start_iot(creds)
        if self._closed:
            # Unloaded during startup; async_shutdown owns the client
            # and no timers should be installed on a closed runtime.
            return
        self._cancel_reauth = async_track_time_interval(
            self.hass, self._async_reauth, REAUTH_INTERVAL
        )
        self._cancel_watchdog = async_track_time_interval(
            self.hass, self._async_watchdog, WATCHDOG_INTERVAL
        )

    async def _async_start_iot(self, creds: GoveeCreds) -> None:
        if self._closed:
            return
        poll_topics = sorted(
            {
                s.sensor.gateway_topic
                for s in self.states.values()
                if s.sensor.gateway_topic
            }
        )
        self._iot_generation += 1
        generation = self._iot_generation
        client = GoveeIotClient(
            creds,
            on_readings=lambda gateway, readings, gen=generation: (
                self._handle_readings_threadsafe(gateway, readings, gen)
            ),
            on_connection=lambda connected, gen=generation: (
                self._handle_connection_threadsafe(connected, gen)
            ),
            poll_topics=poll_topics,
        )
        self._iot = client
        # Building the SSL context (load_default_certs / load_cert_chain) is
        # blocking, so start the client in the executor. Retain the task
        # and shield the wait: cancelling this waiter must not orphan the
        # worker, and async_shutdown waits for it before calling stop().
        start_task = asyncio.ensure_future(
            self.hass.async_add_executor_job(client.start)
        )
        self._iot_start_task = start_task
        await asyncio.shield(start_task)
        # If unloading began during startup, do NOT stop the client
        # here: async_shutdown is solely responsible for stopping it
        # once unloading begins. It waits for this start task, then
        # stops self._iot exactly once, so a stop failure reaches HA
        # instead of being consumed here (first stop clears the
        # client reference before raising; a second stop would no-op
        # and report success).

    async def _async_reauth(self, _now=None) -> None:
        """Refresh credentials and restart the IoT connection."""
        await self._async_restart_iot(reauth=True)

    async def _async_restart_iot(self, *, reauth: bool) -> None:
        """Tear down and restart the IoT stream, optionally re-authenticating.

        The restart runs as a retained task shielded from the caller:
        cancelling a manual refresh must not stop the old client and
        then skip its replacement, leaving monitoring offline (the
        watchdog and refresh both no-op with no client). It still
        stops short of starting a replacement if the entry unloads.
        """
        task = asyncio.ensure_future(
            self._async_restart_iot_serialized(reauth=reauth)
        )
        self._restart_tasks.add(task)
        task.add_done_callback(self._restart_tasks.discard)
        await asyncio.shield(task)

    async def _async_restart_iot_serialized(self, *, reauth: bool) -> None:
        async with self._restart_lock:
            await self._async_restart_iot_locked(reauth=reauth)

    async def _async_restart_iot_locked(self, *, reauth: bool) -> None:
        if self._closed:
            return
        if reauth or self._creds is None:
            try:
                creds = await self.hass.async_add_executor_job(
                    self._cloud.authenticate, None
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Govee re-auth failed: %s", err)
                self._mark_all_unavailable()
                return
            self._creds = creds
        if self._closed:
            # Unloaded while re-authenticating: do not start a new client.
            return
        # The old client is going away either way, and an intentional
        # disconnect suppresses the offline notification -- so mark
        # sensors unavailable now rather than leaving the last reading
        # looking current if anything below fails.
        self._mark_all_unavailable()
        stop_error: Exception | None = None
        if self._iot is not None:
            old_client, self._iot = self._iot, None
            # Invalidate the old client's callbacks before stopping it:
            # queued readings must not restore availability before the
            # replacement connects, especially if disconnect fails.
            self._iot_generation += 1
            stop_task = asyncio.ensure_future(
                self.hass.async_add_executor_job(old_client.stop)
            )
            self._iot_stop_task = stop_task
            try:
                await asyncio.shield(stop_task)
            except Exception as err:  # noqa: BLE001
                # E.g. cert cleanup raising after disconnect. The old
                # client is already disconnected; log and still start
                # the replacement instead of leaving stale readings
                # marked available with no client running.
                stop_error = err
                _LOGGER.warning(
                    "Govee IoT stop failed during restart: %s; "
                    "starting replacement client anyway",
                    err,
                )
            finally:
                if self._iot_stop_task is stop_task:
                    self._iot_stop_task = None
        if self._closed:
            # Unloading skipped the replacement, so shutdown depended
            # on this stop: hand its failure to async_shutdown instead
            # of letting unload report success.
            if stop_error is not None:
                self._shutdown_stop_error = stop_error
            return
        try:
            await self._async_start_iot(self._creds)
        except Exception as err:  # noqa: BLE001
            if not self._closed:
                _LOGGER.warning("Govee IoT restart failed: %s", err)
                self._mark_all_unavailable()
            return
        if self._closed:
            # Unloaded during replacement startup; async_shutdown
            # owns stopping the replacement.
            return
        _LOGGER.debug("Govee IoT stream restarted (reauth=%s)", reauth)

    async def _async_watchdog(self, _now) -> None:
        """Detect a silently dead stream and recover it.

        paho auto-reconnects on a clean disconnect, but a half-open socket can
        stall without notice. Each tick we send a liveness poll; if nothing has
        come back for STALE_AFTER we force a full reconnect (with re-auth, in
        case the cert/token expired).
        """
        if self._closed:
            return
        iot = self._iot
        if iot is None:
            return
        age = iot.last_activity_age()
        if age > STALE_AFTER.total_seconds():
            _LOGGER.warning(
                "No Govee IoT traffic for %.0fs; forcing reconnect", age
            )
            await self._async_restart_iot(reauth=True)
            return
        # Stream looks alive; nudge the gateway so states stay fresh.
        await self.hass.async_add_executor_job(iot.poll_now)

    async def async_poll_now(self) -> None:
        """Manually request a fresh status dump from the gateway(s)."""
        if self._closed:
            return
        iot = self._iot
        if iot is None:
            return
        published = await self.hass.async_add_executor_job(iot.poll_now)
        if not published:
            _LOGGER.debug("Refresh requested while disconnected; reconnecting")
            await self._async_restart_iot(reauth=False)

    # -- threadsafe bridges (called from the paho thread) ----------------- #
    def _handle_readings_threadsafe(
        self, gateway: str, readings: list[SensorReading], generation: int
    ) -> None:
        self.hass.loop.call_soon_threadsafe(
            self._apply_readings, gateway, readings, generation
        )

    def _handle_connection_threadsafe(
        self, connected: bool, generation: int
    ) -> None:
        self.hass.loop.call_soon_threadsafe(
            self._apply_connection, connected, generation
        )

    @callback
    def _apply_readings(
        self,
        gateway: str,
        readings: list[SensorReading],
        generation: int | None = None,
    ) -> None:
        if self._closed:
            return
        if generation is not None and generation != self._iot_generation:
            # Queued callback from a retired client.
            return
        for reading in readings:
            device = self._route.get((gateway, reading.sno))
            if device is None:
                _LOGGER.debug(
                    "Reading for unknown sensor gw=%s sno=%s", gateway, reading.sno
                )
                continue
            state = self.states[device]
            if reading.leak is not None:
                state.leak = reading.leak
            if reading.battery is not None:
                state.battery = reading.battery
            state.available = True
            async_dispatcher_send(self.hass, f"{SIGNAL_UPDATE}_{device}")

    @callback
    def _apply_connection(
        self, connected: bool, generation: int | None = None
    ) -> None:
        if generation is not None and generation != self._iot_generation:
            # Queued callback from a retired client.
            return
        for device, state in self.states.items():
            # Broker connectivity alone does not make a sensor available:
            # it needs a valid, unique route (gateway + sensor index)
            # that incoming frames can actually match. An unpaired
            # sensor, a missing index (-1), or a duplicate
            # gateway/index pair has no usable route.
            sensor = state.sensor
            state.available = bool(
                connected
                and not self._closed
                and sensor.gateway_device
                and sensor.gateway_topic
                and 0 <= sensor.sno <= 255
                and self._route.get((sensor.gateway_device, sensor.sno))
                == device
            )
            async_dispatcher_send(self.hass, f"{SIGNAL_AVAILABILITY}_{device}")

    def _mark_all_unavailable(self) -> None:
        """Flag every sensor unavailable (called from the HA loop)."""
        self._apply_connection(False)

    async def _async_wait_shielded(
        self, task: asyncio.Task
    ) -> tuple[bool, BaseException | None]:
        """Wait for a task; return (waiter_cancelled, worker_error).

        Cancellation of the waiter does not stop the underlying executor
        worker, so keep waiting (shielded) and let the caller re-raise
        the cancellation after cleanup has actually finished. The
        worker's own error is returned, not discarded, so callers can
        surface it instead of reporting a clean shutdown.
        """
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:  # noqa: BLE001
                break
        error = None
        if task.done() and not task.cancelled():
            error = task.exception()
        return cancelled, error

    async def async_shutdown(self) -> None:
        # First, so in-flight setup/restart work cannot start a new
        # client after this returns.
        self._closed = True
        if self._cancel_reauth is not None:
            self._cancel_reauth()
            self._cancel_reauth = None
        if self._cancel_watchdog is not None:
            self._cancel_watchdog()
            self._cancel_watchdog = None
        cancelled = False
        start_task = self._iot_start_task
        if start_task is not None:
            # Startup may still be running in the executor even though
            # its waiter was cancelled. Wait for it before stop(), or
            # start() can finish afterwards and leave a live client.
            start_cancelled, start_error = await self._async_wait_shielded(
                start_task
            )
            cancelled = start_cancelled or cancelled
            if start_error is not None:
                _LOGGER.warning(
                    "Govee IoT startup failed during shutdown: %s", start_error
                )
        # A restart in its stop phase: with _closed set it skips the
        # replacement, so shutdown depends on that stop and waits for
        # it. (A restart still re-authenticating is not waited on --
        # it checks _closed afterwards and starts nothing; waiting
        # would hang unload on a slow cloud call.)
        restart_stop = self._iot_stop_task
        if restart_stop is not None:
            stop_cancelled, restart_stop_error = await self._async_wait_shielded(
                restart_stop
            )
            cancelled = stop_cancelled or cancelled
            if restart_stop_error is not None:
                # Shutdown depended on this stop (no replacement was
                # started); propagate below instead of hiding it.
                if self._shutdown_stop_error is None:
                    self._shutdown_stop_error = restart_stop_error  # type: ignore[assignment]
        iot = self._iot
        self._iot = None
        stop_error = None
        if iot is not None:
            stop_task = asyncio.ensure_future(
                self.hass.async_add_executor_job(iot.stop)
            )
            stop_cancelled, stop_error = await self._async_wait_shielded(
                stop_task
            )
            cancelled = stop_cancelled or cancelled
        if stop_error is None:
            stop_error = self._shutdown_stop_error
        if cancelled:
            raise asyncio.CancelledError from stop_error
        if stop_error is not None:
            # A failed stop is not a clean unload: surface it.
            raise stop_error
