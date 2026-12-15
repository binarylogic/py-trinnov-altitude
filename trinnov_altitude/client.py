"""High-level Trinnov Altitude client optimized for long-running integrations."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import socket
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Protocol

from wakeonlan import send_magic_packet

from trinnov_altitude import const, exceptions
from trinnov_altitude.adapter import AdapterEvent, AltitudeSnapshot, AltitudeStateAdapter, StateDelta, snapshot_from_state
from trinnov_altitude.lifecycle import (
    AltitudeRuntimeState,
    ConnectionErrorInfo,
    ConnectionErrorKind,
    ControlHealth,
    PowerState,
    SyncState,
    TransportState,
    utc_now,
)
from trinnov_altitude.protocol import (
    ErrorMessage,
    Message,
    MetaPresetLoadedMessage,
    OKMessage,
    UnknownMessage,
    parse_message,
)
from trinnov_altitude.state import AltitudeState
from trinnov_altitude.transport import TcpTransport

Callback = Callable[[str, Message | None], None]
AdapterCallback = Callable[[AltitudeSnapshot, list[StateDelta], list[AdapterEvent]], None]
RandomFunc = Callable[[], float]

_SENSITIVE_PROTOCOL_FIELD = re.compile(
    r"\b(?P<key>[A-Z0-9_]*(?:PASSWORD|PASSWD|PASSPHRASE|TOKEN|SECRET|API_KEY|PSK))"
    r'(?P<separator>\s+)(?P<value>"[^"]*"|\S+)',
    re.IGNORECASE,
)


class Transport(Protocol):
    @property
    def connected(self) -> bool: ...

    async def connect(self, timeout: float | None) -> None: ...

    async def close(self) -> None: ...

    async def read_line(self, timeout: float | None) -> str: ...

    async def send_line(self, line: str, timeout: float | None) -> None: ...


class TrinnovAltitudeClient:
    DEFAULT_CLIENT_ID = "py-trinnov-altitude"
    DEFAULT_PORT = 44100
    DEFAULT_CONNECT_TIMEOUT = 2.0
    DEFAULT_COMMAND_TIMEOUT = 2.0
    DEFAULT_READ_TIMEOUT = 30.0
    DEFAULT_RECONNECT_INITIAL_BACKOFF = 1.0
    DEFAULT_RECONNECT_MAX_BACKOFF = 30.0
    DEFAULT_RECONNECT_JITTER = 0.2
    DEFAULT_BOOTSTRAP_SYNC_TIMEOUT = 10.0
    DEFAULT_WAKE_TIMEOUT = 60.0
    WAKE_RETRY_INTERVAL = 5.0
    DEFAULT_SELECTOR_CONVERGENCE_TIMEOUT = 5.0
    DEFAULT_SELECTOR_CONVERGENCE_INTERVAL = 0.25
    DEFAULT_RECONCILE_INTERVAL = 30.0
    # Liveness: when the control link has been quiet for DEFAULT_HEARTBEAT_INTERVAL
    # seconds, send a read-only probe; if no traffic arrives within
    # DEFAULT_HEARTBEAT_TIMEOUT seconds, treat the link as dead and reconnect.
    DEFAULT_HEARTBEAT_INTERVAL = 20.0
    DEFAULT_HEARTBEAT_TIMEOUT = 5.0
    CATALOG_IDLE_TIMEOUT = 0.25
    LIVENESS_PROBE_COMMAND = "get_current_state"

    VOLUME_MIN = -120.0
    VOLUME_MAX = 20.0

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        mac: str | None = None,
        client_id: str = DEFAULT_CLIENT_ID,
        connect_timeout: float | None = DEFAULT_CONNECT_TIMEOUT,
        command_timeout: float | None = DEFAULT_COMMAND_TIMEOUT,
        read_timeout: float | None = DEFAULT_READ_TIMEOUT,
        reconnect_initial_backoff: float = DEFAULT_RECONNECT_INITIAL_BACKOFF,
        reconnect_max_backoff: float = DEFAULT_RECONNECT_MAX_BACKOFF,
        reconnect_jitter: float = DEFAULT_RECONNECT_JITTER,
        auto_reconnect: bool = True,
        heartbeat_interval: float | None = DEFAULT_HEARTBEAT_INTERVAL,
        heartbeat_timeout: float = DEFAULT_HEARTBEAT_TIMEOUT,
        reconcile_interval: float | None = DEFAULT_RECONCILE_INTERVAL,
        logger: logging.Logger | None = None,
        transport_factory: Callable[[], Transport] | None = None,
        sleep_func: Callable[[float], Awaitable[None]] | None = None,
        random_func: RandomFunc | None = None,
        selector_convergence_timeout: float = DEFAULT_SELECTOR_CONVERGENCE_TIMEOUT,
        selector_convergence_interval: float = DEFAULT_SELECTOR_CONVERGENCE_INTERVAL,
        *,
        wol_host: str = "255.255.255.255",
        wol_port: int = 9,
        wol_interface: str | None = None,
        wol_family: socket.AddressFamily = socket.AF_INET,
        bootstrap_sync_timeout: float = DEFAULT_BOOTSTRAP_SYNC_TIMEOUT,
        wake_timeout: float = DEFAULT_WAKE_TIMEOUT,
    ) -> None:
        if mac is not None:
            self.validate_mac(mac)

        if not wol_host.strip():
            raise ValueError("wol_host must not be empty")
        if not 1 <= wol_port <= 65535:
            raise ValueError("wol_port must be between 1 and 65535")
        if wol_family not in (socket.AF_INET, socket.AF_INET6):
            raise ValueError("wol_family must be AF_INET or AF_INET6")
        self.wol_host = wol_host.strip()
        self.wol_port = wol_port
        self.wol_interface = wol_interface.strip() or None if wol_interface is not None else None
        self.wol_family = wol_family
        if not math.isfinite(bootstrap_sync_timeout) or bootstrap_sync_timeout <= 0:
            raise ValueError("bootstrap_sync_timeout must be finite and positive")
        if not math.isfinite(wake_timeout) or wake_timeout <= 0:
            raise ValueError("wake_timeout must be finite and positive")
        self._bootstrap_sync_timeout = bootstrap_sync_timeout
        self._wake_timeout = wake_timeout

        self.host = host
        self.port = port
        self.mac = mac
        self.client_id = client_id
        self.connect_timeout = connect_timeout
        self.command_timeout = command_timeout
        self.read_timeout = read_timeout

        self.reconnect_initial_backoff = reconnect_initial_backoff
        self.reconnect_max_backoff = reconnect_max_backoff
        self.reconnect_jitter = reconnect_jitter
        self.auto_reconnect = auto_reconnect
        self.heartbeat_interval = heartbeat_interval
        self.heartbeat_timeout = heartbeat_timeout
        if reconcile_interval is not None and reconcile_interval <= 0:
            raise ValueError("reconcile_interval must be positive or None")
        self.reconcile_interval = reconcile_interval
        if not math.isfinite(selector_convergence_timeout) or selector_convergence_timeout <= 0:
            raise ValueError("selector_convergence_timeout must be finite and positive")
        if not math.isfinite(selector_convergence_interval) or selector_convergence_interval < 0:
            raise ValueError("selector_convergence_interval must be finite and nonnegative")
        self.selector_convergence_timeout = selector_convergence_timeout
        self.selector_convergence_interval = selector_convergence_interval

        self.logger = logger if logger is not None else logging.getLogger(__name__)
        self.state = AltitudeState()
        self.runtime = AltitudeRuntimeState()

        self._callbacks: set[Callback] = set()
        self._listen_task: asyncio.Task[None] | None = None
        self._reconcile_task: asyncio.Task[None] | None = None
        self._sync_event = asyncio.Event()
        self._disconnected_event = asyncio.Event()
        self._disconnected_event.set()
        self._power_off_task: asyncio.Task[None] | None = None
        self._wake_timer: asyncio.TimerHandle | None = None
        self._background = False
        self._bootstrap_deadline: float | None = None
        self._stopping = False
        self._probe_outstanding = False

        self._transport_factory = transport_factory or (lambda: TcpTransport(self.host, self.port))
        self._transport: Transport | None = None

        self._sleep = sleep_func or asyncio.sleep
        self._random = random_func or random.random

        self._command_lock = asyncio.Lock()
        self._ack_waiters: deque[asyncio.Future[Message]] = deque()
        self._unknown_message_count = 0
        self._unknown_message_samples: deque[str] = deque(maxlen=20)

    @property
    def connected(self) -> bool:
        return self._transport is not None and self._transport.connected

    @property
    def snapshot(self) -> AltitudeSnapshot:
        """Return the current protocol and runtime state as one immutable snapshot."""
        return snapshot_from_state(self.state, self.runtime)

    @classmethod
    def validate_mac(cls, mac_address: str) -> bool:
        pattern = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}([0-9A-Fa-f]{2})$")
        if pattern.match(mac_address.lower()) is None:
            raise exceptions.MalformedMacAddressError(mac_address)
        return True

    def register_callback(self, callback: Callback) -> None:
        self._callbacks.add(callback)

    def deregister_callback(self, callback: Callback) -> None:
        self._callbacks.discard(callback)

    def register_adapter_callback(self, adapter: AltitudeStateAdapter, callback: AdapterCallback) -> Callback:
        """Register a callback that receives adapter snapshots, deltas and events."""

        def wrapped(event: str, message: Message | None) -> None:
            if event == "received_message" and message is None:
                return
            if event not in {"received_message", "state_changed", "runtime_changed", "connected", "disconnected"}:
                return

            initial = adapter.last_snapshot is None
            snapshot, deltas, events = adapter.update(self.state, self.runtime)

            if initial:
                callback(snapshot, deltas, [AdapterEvent(kind="initial", payload={}), *events])
                return

            if not deltas and not events:
                return

            callback(snapshot, deltas, events)

        self.register_callback(wrapped)
        return wrapped

    def deregister_adapter_callback(self, callback: Callback) -> None:
        """Deregister a callback previously returned by ``register_adapter_callback``."""
        self.deregister_callback(callback)

    async def start(self, *, background: bool = False) -> None:
        """Start the session. In background mode, the listener also owns initial bootstrap."""
        if self._listen_task is not None and not self._listen_task.done():
            self._ensure_reconcile_task()
            return

        self._stopping = False
        self._background = background
        if not background:
            await self._connect_and_bootstrap()
        self._listen_task = asyncio.create_task(self._listen_loop(connect_first=background))
        self._ensure_reconcile_task()

    async def stop(self) -> None:
        self._stopping = True
        self._background = False
        if self.runtime.power is PowerState.WAKING:
            self._set_runtime(power=PowerState.UNKNOWN)
        if self._power_off_task is not None and not self._power_off_task.done():
            self._power_off_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._power_off_task

        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reconcile_task
            self._reconcile_task = None

        if self._listen_task is not None:
            self._listen_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._listen_task
            self._listen_task = None

        await self._disconnect_statefully()

    async def wait_synced(self, timeout: float | None = 10.0) -> None:
        if timeout is None:
            await self._sync_event.wait()
            return
        await asyncio.wait_for(self._sync_event.wait(), timeout=timeout)

    async def command(
        self,
        line: str,
        wait_for_ack: bool = False,
        ack_timeout: float | None = None,
        send_timeout: float | None = None,
    ) -> Message | None:
        return await self._command(
            line,
            wait_for_ack=wait_for_ack,
            ack_timeout=ack_timeout,
            send_timeout=send_timeout,
        )

    async def _connect_and_bootstrap(self) -> None:
        if self.connected:
            return

        self._set_runtime(
            transport=TransportState.CONNECTING,
            sync=SyncState.SYNCING,
            control=ControlHealth.CONNECTING,
        )
        self._sync_event.clear()
        self._probe_outstanding = False
        self.state.reset_runtime_values()

        self._transport = self._transport_factory()
        try:
            await self._transport.connect(timeout=self.connect_timeout)
        except Exception as err:
            self._transport = None
            self._set_runtime(
                transport=TransportState.DISCONNECTED,
                sync=SyncState.UNSYNCED,
                control=ControlHealth.UNAVAILABLE,
                last_error=_connection_error_info(err),
            )
            raise

        self._disconnected_event.clear()
        self.state.bypass = False
        self.state.dim = False
        self.state.mute = False

        connected_changes: dict[str, object] = {
            "transport": TransportState.CONNECTED,
            "sync": SyncState.SYNCING,
            "control": ControlHealth.CONNECTING,
            "last_connected_at": utc_now(),
        }
        if self.runtime.power is PowerState.OFF:
            connected_changes["power"] = PowerState.UNKNOWN
        self._set_runtime(
            **connected_changes,
        )

        self._emit("connected", None)

        try:
            await self._command(f"id {self.client_id}")
            await self._command("get_current_state")
            await self._command("upmixer")
        except (exceptions.NotConnectedError, OSError, TimeoutError) as err:
            await self._disconnect_statefully(err)
            raise exceptions.ConnectionFailedError(err) from err
        if self._background:
            self._bootstrap_deadline = asyncio.get_running_loop().time() + self._bootstrap_sync_timeout

    async def _disconnect_statefully(self, error: Exception | None = None) -> None:
        transport = self._transport
        self._transport = None

        self._sync_event.clear()
        self._bootstrap_deadline = None
        self._probe_outstanding = False
        self.state.reset_runtime_values()
        changes: dict[str, object] = {
            "transport": TransportState.DISCONNECTED,
            "sync": SyncState.UNSYNCED,
            "control": ControlHealth.UNAVAILABLE,
            "last_disconnected_at": utc_now(),
        }
        if error is not None:
            changes["last_error"] = _connection_error_info(error)
        if self.runtime.power == PowerState.READY:
            changes["power"] = PowerState.UNKNOWN
        self._set_runtime(**changes)

        while self._ack_waiters:
            waiter = self._ack_waiters.popleft()
            if not waiter.done():
                waiter.set_exception(exceptions.NotConnectedError())

        if transport is not None:
            with suppress(OSError, exceptions.NotConnectedError):
                await transport.close()
        self._disconnected_event.set()
        if transport is not None:
            self._emit("disconnected", None)

    async def _listen_loop(self, *, connect_first: bool = False) -> None:
        try:
            if connect_first and not await self._attempt_reconnect_until_success(initial=True):
                return
            while not self._stopping:
                try:
                    await self._read_and_dispatch()
                except asyncio.TimeoutError:
                    if self.state.commit_pending_catalogs():
                        self._update_runtime_from_protocol()
                        self._emit("state_changed", None)
                        continue
                    if not await self._handle_read_timeout():
                        continue
                    if not await self._reconnect_after(
                        exceptions.NotConnectedError("Liveness probe timed out; reconnecting.")
                    ):
                        break
                except (exceptions.NotConnectedError, exceptions.ConnectionTimeoutError, OSError) as err:
                    if not await self._reconnect_after(err):
                        break
        except asyncio.CancelledError:
            pass

    def _ensure_reconcile_task(self) -> None:
        if self.reconcile_interval is None:
            return
        if self._reconcile_task is not None and not self._reconcile_task.done():
            return
        self._reconcile_task = asyncio.create_task(self._reconcile_loop())

    async def _reconcile_loop(self) -> None:
        """Periodically refresh authoritative state, independent of push traffic."""
        if self.reconcile_interval is None:
            return
        while not self._stopping:
            await asyncio.sleep(self.reconcile_interval)
            if self._stopping:
                return
            if not self.connected:
                continue
            try:
                await self.state_get_current()
            except (asyncio.TimeoutError, exceptions.NotConnectedError, OSError) as err:
                self.logger.debug("Periodic Trinnov state reconciliation failed: %s", err)

    async def _read_and_dispatch(self) -> None:
        line = await self._read_line()
        message = parse_message(line)
        events = self.state.apply(message)
        if isinstance(message, UnknownMessage) and not events:
            self._record_unknown_message(message.raw_message)
        if isinstance(message, MetaPresetLoadedMessage):
            await self._refresh_authoritative_selectors()

        if isinstance(message, ErrorMessage):
            self.logger.error("Received error from Trinnov Altitude: %s", message.error)

        self._resolve_ack_waiter(message)
        self._probe_outstanding = False
        self._update_runtime_from_protocol(last_message_at=utc_now())
        self._emit("received_message", message)

    async def _reconnect_after(self, error: Exception) -> bool:
        """Disconnect statefully, then reconnect. Returns False when the loop should stop."""
        await self._disconnect_statefully(error)
        return await self._attempt_reconnect_until_success()

    def _record_unknown_message(self, line: str) -> None:
        line = _redact_sensitive_protocol_fields(line)
        self._unknown_message_count += 1
        self._unknown_message_samples.append(line)
        if self._unknown_message_count <= 5:
            self.logger.warning("Unknown protocol message: %s", line)
            return
        if self._unknown_message_count % 100 == 0:
            self.logger.warning(
                "Unknown protocol messages seen=%s latest=%s",
                self._unknown_message_count,
                line,
            )

    @property
    def unknown_message_count(self) -> int:
        return self._unknown_message_count

    @property
    def recent_unknown_messages(self) -> tuple[str, ...]:
        return tuple(self._unknown_message_samples)

    def _resolve_ack_waiter(self, message: Message) -> None:
        if not isinstance(message, (OKMessage, ErrorMessage)):
            return
        if not self._ack_waiters:
            return

        waiter = self._ack_waiters.popleft()
        if not waiter.done():
            waiter.set_result(message)

    async def _attempt_reconnect_until_success(self, *, initial: bool = False) -> bool:
        if self._stopping or not (initial or self.auto_reconnect):
            return False

        delay = max(0.0, self.reconnect_initial_backoff)

        while not self._stopping:
            try:
                await self._connect_and_bootstrap()
                return True
            except (exceptions.ConnectionFailedError, exceptions.ConnectionTimeoutError, OSError):
                if not self.auto_reconnect:
                    return False
                capped_delay = min(delay, self.reconnect_max_backoff)
                jitter_amount = capped_delay * self.reconnect_jitter * self._random()
                self._emit("reconnect_scheduled", None)
                await self._sleep(capped_delay + jitter_amount)
                delay = min(max(capped_delay * 2, self.reconnect_initial_backoff), self.reconnect_max_backoff)

        return False

    async def _read_line(self) -> str:
        if self._transport is None:
            raise exceptions.NotConnectedError()
        timeout = self._read_line_timeout()
        deadline = self._bootstrap_deadline
        if deadline is None:
            return await self._transport.read_line(timeout=timeout)
        loop = asyncio.get_running_loop()
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise exceptions.ConnectionTimeoutError("Timed out waiting for Trinnov protocol bootstrap.")
        try:
            return await self._transport.read_line(timeout=remaining if timeout is None else min(timeout, remaining))
        except asyncio.TimeoutError as err:
            if loop.time() >= deadline and not self.state.has_pending_catalogs:
                raise exceptions.ConnectionTimeoutError("Timed out waiting for Trinnov protocol bootstrap.") from err
            raise

    def _read_line_timeout(self) -> float | None:
        """Read timeout for the current cycle, tightened so liveness probes fire on time."""
        if self.heartbeat_interval is None:
            timeout = self.read_timeout
        elif self._probe_outstanding:
            # A probe is in flight; only wait for the probe-response window.
            timeout = self.heartbeat_timeout
        elif self.read_timeout is None:
            timeout = self.heartbeat_interval
        else:
            timeout = min(self.read_timeout, self.heartbeat_interval)

        if self.state.has_pending_catalogs:
            return self.CATALOG_IDLE_TIMEOUT if timeout is None else min(timeout, self.CATALOG_IDLE_TIMEOUT)
        return timeout

    async def _handle_read_timeout(self) -> bool:
        """Decide what a read timeout means.

        Returns ``True`` when the link is dead and the caller should reconnect,
        ``False`` when the loop should simply keep reading. A read timeout alone
        is ambiguous: a healthy push connection is silent whenever nothing is
        changing. To disambiguate we send a cheap read-only probe and require the
        device to answer; a silent socket (idle-killed half-open, or a wedged
        control thread) never answers and is reconnected.
        """
        if self.heartbeat_interval is None:
            # Liveness disabled: preserve the historical "keep waiting" behavior.
            return False

        if self._probe_outstanding:
            # We already probed and still received nothing within heartbeat_timeout.
            self._probe_outstanding = False
            self.logger.warning(
                "Trinnov Altitude liveness probe got no response within %.1fs; reconnecting.",
                self.heartbeat_timeout,
            )
            return True

        if self._seconds_since_last_message() < self.heartbeat_interval:
            # The link has been active recently; nothing to do.
            return False

        try:
            await self._send_liveness_probe()
        except (asyncio.TimeoutError, exceptions.NotConnectedError, OSError):
            # The probe could not be written; reconnect immediately.
            return True

        self._probe_outstanding = True
        return False

    async def _send_liveness_probe(self) -> None:
        """Send a read-only command to elicit traffic and detect a dead link."""
        await self._command(self.LIVENESS_PROBE_COMMAND)

    def _seconds_since_last_message(self) -> float:
        reference = self.runtime.last_message_at or self.runtime.last_connected_at
        if reference is None:
            return float("inf")
        return (utc_now() - reference).total_seconds()

    async def _command(
        self,
        line: str,
        wait_for_ack: bool = False,
        ack_timeout: float | None = None,
        send_timeout: float | None = None,
    ) -> Message | None:
        if self._transport is None:
            raise exceptions.NotConnectedError()

        waiter: asyncio.Future[Message] | None = None

        async with self._command_lock:
            if wait_for_ack:
                loop = asyncio.get_running_loop()
                waiter = loop.create_future()
                self._ack_waiters.append(waiter)

            try:
                actual_timeout = self.command_timeout if send_timeout is None else send_timeout
                await self._transport.send_line(line, timeout=actual_timeout)
            except Exception:
                if waiter is not None and waiter in self._ack_waiters:
                    self._ack_waiters.remove(waiter)
                raise

        if waiter is None:
            return None

        timeout = self.command_timeout if ack_timeout is None else ack_timeout
        try:
            ack_message = await asyncio.wait_for(waiter, timeout=timeout)
        except asyncio.TimeoutError:
            if waiter in self._ack_waiters:
                self._ack_waiters.remove(waiter)
            raise

        if isinstance(ack_message, ErrorMessage):
            raise exceptions.CommandRejectedError(line, ack_message.error)

        return ack_message

    def _emit(self, event: str, message: Message | None) -> None:
        for callback in tuple(self._callbacks):
            try:
                callback(event, message)
            except Exception:
                self.logger.exception("Callback raised an exception during '%s'", event)

    def _set_runtime(self, **changes: object) -> None:
        previous = self.runtime
        current = previous.with_changes(**changes)
        if current == previous:
            return
        if current.power is not PowerState.WAKING and self._wake_timer is not None:
            self._wake_timer.cancel()
            self._wake_timer = None
        self.runtime = current
        self._emit("runtime_changed", None)

    def _update_runtime_from_protocol(self, **changes: object) -> None:
        synced = self.state.synced
        if synced:
            self._bootstrap_deadline = None
            changes["sync"] = SyncState.SYNCED
            if self.runtime.power is not PowerState.OFF:
                changes.update(power=PowerState.READY, control=ControlHealth.AVAILABLE)
        self._set_runtime(**changes)
        if synced:
            self._sync_event.set()

    async def _refresh_authoritative_selectors(self) -> None:
        await self.preset_get()
        await self.source_get()

    @property
    def volume(self) -> float | None:
        return self.state.volume

    @property
    def volume_percentage(self) -> float | None:
        if self.state.volume is None:
            return None
        return ((self.state.volume - self.VOLUME_MIN) / (self.VOLUME_MAX - self.VOLUME_MIN)) * 100

    def power_on_available(self) -> bool:
        return self.mac is not None

    def power_on(self) -> None:
        if self.mac is None:
            raise exceptions.NoMacAddressError()
        if (self._power_off_task is not None and not self._power_off_task.done()) or (
            self.connected and self.runtime.power is PowerState.OFF
        ):
            raise exceptions.CommandRejectedError("power_on", "shutdown is still completing; await wake()")
        if self.connected and self.state.synced:
            self._set_runtime(power=PowerState.READY)
            return
        if self._wake_timer is not None:
            return
        self._send_wake_packet(self.mac)
        self._set_runtime(power=PowerState.WAKING)
        if self._background:
            loop = asyncio.get_running_loop()
            now = loop.time()
            deadline = now + self._wake_timeout
            self._wake_timer = loop.call_at(min(now + self.WAKE_RETRY_INTERVAL, deadline), self._poll_wake, deadline)

    def _send_wake_packet(self, mac: str) -> None:
        send_magic_packet(
            mac,
            ip_address=self.wol_host,
            port=self.wol_port,
            interface=self.wol_interface,
            address_family=self.wol_family,
        )

    async def wake(self, shutdown_timeout: float = 60.0) -> None:
        """Send wake only after an earlier accepted shutdown has disconnected."""
        if self._power_off_task is not None and not self._power_off_task.done():
            await asyncio.shield(self._power_off_task)
        if self.runtime.power is PowerState.OFF and self.connected:
            try:
                await asyncio.wait_for(self._disconnected_event.wait(), shutdown_timeout)
            except asyncio.TimeoutError as err:
                raise exceptions.CommandConvergenceTimeoutError("shutdown disconnect before wake", shutdown_timeout) from err
        self.power_on()

    def _poll_wake(self, deadline: float) -> None:
        """Retry an explicit wake while offline, until bootstrap succeeds or the deadline expires."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        if now >= deadline:
            self._set_runtime(
                power=PowerState.UNKNOWN,
                last_error=ConnectionErrorInfo(
                    kind=ConnectionErrorKind.WAKE_TIMEOUT,
                    message="Timed out waiting for the Trinnov Altitude to become ready after Wake-on-LAN.",
                    at=utc_now(),
                ),
            )
            return
        if not self.connected and self.mac is not None:
            try:
                self._send_wake_packet(self.mac)
            except OSError as err:
                self.logger.debug("Trinnov Wake-on-LAN retry failed: %s", err)
        self._wake_timer = loop.call_at(min(now + self.WAKE_RETRY_INTERVAL, deadline), self._poll_wake, deadline)

    async def power_off(self) -> None:
        """Request acknowledged shutdown, retaining its result if a caller cancels."""
        if self._power_off_task is None or self._power_off_task.done():
            self._power_off_task = asyncio.create_task(self._power_off_acknowledged())
            self._power_off_task.add_done_callback(self._power_off_finished)
        await asyncio.shield(self._power_off_task)

    async def _power_off_acknowledged(self) -> None:
        await self._command("power_off_SECURED_FHZMCH48FE", wait_for_ack=True)
        self._set_runtime(power=PowerState.OFF, control=ControlHealth.UNAVAILABLE)

    def _power_off_finished(self, task: asyncio.Task[None]) -> None:
        # Retrieve errors even if the requesting automation was cancelled.
        if not task.cancelled() and (error := task.exception()) is not None:
            self.logger.warning("Trinnov shutdown request failed: %s", error)

    async def preset_get(self) -> None:
        await self._command("get_current_preset")

    async def preset_label_get(self, preset_id: int) -> None:
        await self._command(f"get_label {preset_id}")

    async def presets_get_all(self) -> None:
        await self._command("get_all_label")

    async def preset_set(self, preset_id: int) -> None:
        if self.state.current_preset_index == preset_id:
            return
        await self._command(f"loadp {preset_id}")
        await self._refresh_until(
            refresh=self.preset_get,
            predicate=lambda: self.state.current_preset_index == preset_id,
            description=f"preset {preset_id} to become active",
        )

    async def source_get(self) -> None:
        await self._command("get_current_profile")

    async def source_name_get(self, source_id: int) -> None:
        await self._command(f"get_profile_name {source_id}")

    async def source_set(self, source_id: int) -> None:
        await self._command_until(
            command=lambda: self._command(f"profile {source_id}"),
            refresh=self.source_get,
            predicate=lambda: self.state.current_source_index == source_id,
            description=f"source {source_id} to become active",
        )

    async def source_set_by_name(self, name: str) -> None:
        for source_id, source_name in self.state.sources.items():
            if source_name == name:
                await self.source_set(source_id)
                return
        raise ValueError(f"Unknown source name: {name}")

    async def _refresh_until(
        self,
        refresh: Callable[[], Awaitable[None]],
        predicate: Callable[[], bool],
        description: str,
    ) -> None:
        """Poll authoritative state with a deadline that also bounds query I/O."""

        async def poll() -> None:
            while True:
                await refresh()
                await self._sleep(0)
                if predicate():
                    return
                await self._sleep(self.selector_convergence_interval)

        try:
            await asyncio.wait_for(poll(), timeout=self.selector_convergence_timeout)
        except asyncio.TimeoutError as err:
            raise exceptions.CommandConvergenceTimeoutError(description, self.selector_convergence_timeout) from err

    async def _command_until(
        self,
        command: Callable[[], Awaitable[Message | None]],
        refresh: Callable[[], Awaitable[None]],
        predicate: Callable[[], bool],
        description: str,
    ) -> None:
        if predicate():
            return

        async def command_and_refresh() -> None:
            await command()
            await refresh()

        await self._refresh_until(command_and_refresh, predicate, description)

    async def remapping_mode_set(self, mode: const.RemappingMode) -> None:
        await self._command(f"remapping_mode {mode.value}")

    async def upmixer_get(self) -> None:
        await self._command("upmixer")

    async def upmixer_set(self, mode: const.UpmixerMode) -> None:
        await self._command(f"upmixer {mode.value}")
        # Acceptance precedes application: repeat readbacks, never the setting.
        await self._refresh_until(
            refresh=self.upmixer_get,
            predicate=lambda: self.state.upmixer == mode.value,
            description=f"upmixer {mode.value} to become active",
        )

    async def state_get_current(self) -> None:
        await self._command("get_current_state")

    async def volume_get(self) -> None:
        await self._command("send volume")

    async def volume_set(self, db: float) -> None:
        target = round(db, 1)
        await self._command(f"volume {target}")
        await self.volume_get()

    async def volume_adjust(self, delta: float) -> None:
        await self._command(f"dvolume {delta}")

    async def volume_up(self) -> None:
        await self.volume_adjust(0.5)

    async def volume_down(self) -> None:
        await self.volume_adjust(-0.5)

    async def volume_ramp(self, db: float, duration: int) -> None:
        await self._command(f"volume_ramp {db} {duration}")

    async def volume_percentage_set(self, percentage: float) -> None:
        if not (0 <= percentage <= 100):
            raise ValueError("Percentage must be between 0 and 100")
        volume = ((percentage / 100) * (self.VOLUME_MAX - self.VOLUME_MIN)) + self.VOLUME_MIN
        await self.volume_set(round(volume, 1))

    async def change_page(self, delta: int) -> None:
        await self._command(f"change_page {delta}")

    async def page_down(self) -> None:
        await self.change_page(-1)

    async def page_up(self) -> None:
        await self.change_page(1)

    async def bypass_set(self, state: bool) -> None:
        await self._command(f"bypass {int(state)}")

    async def bypass_on(self) -> None:
        await self.bypass_set(True)

    async def bypass_off(self) -> None:
        await self.bypass_set(False)

    async def bypass_toggle(self) -> None:
        await self._command("bypass 2")

    async def mute_set(self, state: bool) -> None:
        await self._command(f"mute {int(state)}")

    async def mute_on(self) -> None:
        await self.mute_set(True)

    async def mute_off(self) -> None:
        await self.mute_set(False)

    async def mute_toggle(self) -> None:
        await self._command("mute 2")

    async def dim_set(self, state: bool) -> None:
        await self._command(f"dim {int(state)}")

    async def dim_on(self) -> None:
        await self.dim_set(True)

    async def dim_off(self) -> None:
        await self.dim_set(False)

    async def dim_toggle(self) -> None:
        await self._command("dim 2")

    async def front_display_set(self, state: bool) -> None:
        await self._command(f"fav_light {int(state)}")

    async def front_display_on(self) -> None:
        await self.front_display_set(True)

    async def front_display_off(self) -> None:
        await self.front_display_set(False)

    async def front_display_toggle(self) -> None:
        await self._command("fav_light 2")

    async def optimization_set(self, state: bool) -> None:
        await self._command(f"quick_optimized {int(state)}")

    async def optimization_on(self) -> None:
        await self.optimization_set(True)

    async def optimization_off(self) -> None:
        await self.optimization_set(False)

    async def optimization_toggle(self) -> None:
        await self._command("quick_optimized 2")

    async def acoustic_correction_set(self, state: bool) -> None:
        await self._command(f"use_acoustic_correct {int(state)}")

    async def acoustic_correction_on(self) -> None:
        await self.acoustic_correction_set(True)

    async def acoustic_correction_off(self) -> None:
        await self.acoustic_correction_set(False)

    async def acoustic_correction_toggle(self) -> None:
        await self._command("use_acoustic_correct 2")

    async def level_alignment_set(self, state: bool) -> None:
        await self._command(f"use_level_alignment {int(state)}")

    async def level_alignment_on(self) -> None:
        await self.level_alignment_set(True)

    async def level_alignment_off(self) -> None:
        await self.level_alignment_set(False)

    async def level_alignment_toggle(self) -> None:
        await self._command("use_level_alignment 2")

    async def time_alignment_set(self, state: bool) -> None:
        await self._command(f"use_time_alignment {int(state)}")

    async def time_alignment_on(self) -> None:
        await self.time_alignment_set(True)

    async def time_alignment_off(self) -> None:
        await self.time_alignment_set(False)

    async def time_alignment_toggle(self) -> None:
        await self._command("use_time_alignment 2")

    async def bye(self) -> None:
        await self._command("bye")


def _connection_error_info(error: Exception) -> ConnectionErrorInfo:
    if isinstance(error, exceptions.ConnectionFailedError):
        kind = ConnectionErrorKind.CONNECTION_FAILED
    elif isinstance(error, (exceptions.ConnectionTimeoutError, TimeoutError)):
        kind = ConnectionErrorKind.CONNECTION_TIMEOUT
    elif isinstance(error, exceptions.NotConnectedError):
        kind = ConnectionErrorKind.NOT_CONNECTED
    elif isinstance(error, OSError):
        kind = ConnectionErrorKind.OS_ERROR
    else:
        kind = ConnectionErrorKind.UNKNOWN
    return ConnectionErrorInfo(kind=kind, message=str(error), at=utc_now())


def _redact_sensitive_protocol_fields(line: str) -> str:
    """Redact credential-like fields before sampling or logging unknown messages."""
    return _SENSITIVE_PROTOCOL_FIELD.sub(
        lambda match: f'{match["key"]}{match["separator"]}"<redacted>"',
        line,
    )
