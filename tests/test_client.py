import asyncio
import contextlib
from collections import deque

import pytest

from trinnov_altitude import const
from trinnov_altitude.adapter import AltitudeStateAdapter
from trinnov_altitude.client import TrinnovAltitudeClient
from trinnov_altitude.exceptions import (
    CommandConvergenceTimeoutError,
    CommandRejectedError,
    ConnectionFailedError,
    MalformedMacAddressError,
    NotConnectedError,
)
from trinnov_altitude.lifecycle import (
    ConnectionErrorKind,
    ControlHealth,
    PowerState,
    SyncState,
    TransportState,
)


class FakeTransport:
    def __init__(self, incoming_lines=None, connect_exception=None):
        self.connected = False
        self.sent: list[str] = []
        self.connect_calls = 0
        self.close_calls = 0
        self._incoming = asyncio.Queue()
        self._connect_exception = connect_exception

        for line in incoming_lines or []:
            self._incoming.put_nowait(line)

    async def connect(self, timeout):
        self.connect_calls += 1
        if self._connect_exception is not None:
            raise self._connect_exception
        self.connected = True

    async def close(self):
        self.close_calls += 1
        self.connected = False

    async def read_line(self, timeout):
        if not self.connected:
            raise NotConnectedError()

        if timeout is None:
            item = await self._incoming.get()
        else:
            item = await asyncio.wait_for(self._incoming.get(), timeout=timeout)

        if item is None:
            self.connected = False
            raise NotConnectedError("Connection closed by peer.")

        return item

    async def send_line(self, line, timeout):
        if not self.connected:
            raise NotConnectedError()
        self.sent.append(line)

    def push(self, line):
        self._incoming.put_nowait(line)


class FakeTransportFactory:
    def __init__(self, transports):
        self._transports = deque(transports)

    def __call__(self):
        return self._transports.popleft()


def synced_lines(version="4.3.2", device_id="1", preset="Builtin", source="Apple TV"):
    return [
        f"Welcome on Trinnov Optimizer (Version {version}, ID {device_id})",
        "LABELS_CLEAR",
        f"LABEL 0: {preset}",
        "PROFILES_CLEAR",
        f"PROFILE 0: {source}",
        "CURRENT_PRESET 0",
        "CURRENT_PROFILE 0",
        "UPMIXER auto",
    ]


class CloseRaisesNotConnectedTransport(FakeTransport):
    async def close(self):
        self.close_calls += 1
        self.connected = False
        raise NotConnectedError()


class BootstrapFailureTransport(FakeTransport):
    """A transport that fails while bootstrap commands are being written."""

    def __init__(self, fail_on, error):
        super().__init__()
        self._fail_on = fail_on
        self._error = error

    async def send_line(self, line, timeout):
        if line == self._fail_on:
            raise self._error
        await super().send_line(line, timeout)


class ProbeRespondingTransport(FakeTransport):
    """A transport that answers liveness probes, simulating a healthy idle link."""

    async def send_line(self, line, timeout):
        await super().send_line(line, timeout)
        if line == TrinnovAltitudeClient.LIVENESS_PROBE_COMMAND:
            self.push("VOLUME -40.0")


class ProbeSendTimeoutTransport(FakeTransport):
    """A transport whose liveness probe write times out after bootstrap."""

    def __init__(self, incoming_lines=None, connect_exception=None):
        super().__init__(incoming_lines=incoming_lines, connect_exception=connect_exception)
        self.probe_send_timeouts = 0

    async def send_line(self, line, timeout):
        if line == TrinnovAltitudeClient.LIVENESS_PROBE_COMMAND and self.sent.count(line) >= 1:
            self.probe_send_timeouts += 1
            raise asyncio.TimeoutError()
        await super().send_line(line, timeout)


class ReconcileRespondingTransport(FakeTransport):
    """A transport that reports an external source change on reconciliation."""

    async def send_line(self, line, timeout):
        await super().send_line(line, timeout)
        if line == "get_current_state" and self.sent.count(line) >= 2:
            self.push("CURRENT_PROFILE 1")


class ReconcileSendFailureTransport(FakeTransport):
    """A transport with one transient reconciliation write failure."""

    def __init__(self, incoming_lines=None, connect_exception=None):
        super().__init__(incoming_lines=incoming_lines, connect_exception=connect_exception)
        self.reconcile_attempts = 0

    async def send_line(self, line, timeout):
        if line == "get_current_state" and self.sent.count(line) >= 1:
            self.reconcile_attempts += 1
            if self.reconcile_attempts == 1:
                raise NotConnectedError("transient reconcile failure")
        await super().send_line(line, timeout)


@pytest.mark.asyncio
async def test_validate_mac():
    with pytest.raises(MalformedMacAddressError):
        TrinnovAltitudeClient.validate_mac("malformed")

    assert TrinnovAltitudeClient.validate_mac("c8:7f:54:7a:eb:c2")


@pytest.mark.asyncio
async def test_start_and_stop_are_idempotent():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    reconcile_task = client._reconcile_task
    await client.start()
    await client.wait_synced(timeout=1)

    assert transport.connect_calls == 1
    assert "get_current_state" in transport.sent
    assert "upmixer" in transport.sent
    assert client._reconcile_task is reconcile_task

    await client.stop()
    await client.stop()

    assert transport.close_calls == 1
    assert client._reconcile_task is None


@pytest.mark.asyncio
async def test_sync_allows_missing_catalog_clear_messages():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 4.3.2, ID 42)",
            "LABELS_CLEAR",
            "PROFILES_CLEAR",
            "CURRENT_PRESET 0",
            "CURRENT_PROFILE 0",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    assert client.state.synced is True
    assert client.state.preset is None
    assert client.state.source is None

    await client.stop()


@pytest.mark.asyncio
async def test_sync_allows_altitude_ci_style_startup_without_catalogs():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 5.3.0pre3+#+, ID 19923109)",
            "IDENTS with_tsf,altitude_ci,decoder_dolby",
            "CURRENT_PRESET 0",
            "META_PRESET_LOADED 0",
            "CURRENT_PRESET 0",
            "CURRENT_PROFILE 0",
            "DECODER NONAUDIO 0 PLAYABLE 0 DECODER none UPMIXER none",
            "UPMIXER auto",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.wait_for(_wait_for(lambda: client.state.upmixer == "auto"), timeout=1)
    await asyncio.wait_for(
        _wait_for(lambda: client.state.active_upmixer == "none"),
        timeout=1,
    )

    assert client.state.synced is True
    assert client.state.version == "5.3.0pre3+#+"
    assert client.state.id == "19923109"
    assert client.state.current_preset_index == 0
    assert client.state.current_source_index == 0
    assert client.state.active_upmixer == "none"
    assert client.state.upmixer == "auto"
    assert "get_current_preset" in transport.sent
    assert "get_current_profile" in transport.sent

    await client.stop()


@pytest.mark.asyncio
async def test_upmixer_getter_keeps_configured_and_active_values_distinct():
    transport = FakeTransport(
        incoming_lines=[
            *synced_lines(),
            "DECODER NONAUDIO 0 PLAYABLE 1 DECODER ATMOS TrueHD UPMIXER none",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.wait_for(_wait_for(lambda: client.state.upmixer == "auto"), timeout=1)
    await asyncio.wait_for(
        _wait_for(lambda: client.state.active_upmixer == "none"),
        timeout=1,
    )

    assert client.state.upmixer == "auto"
    assert client.state.active_upmixer == "none"

    await client.stop()


@pytest.mark.asyncio
async def test_meta_preset_loaded_refreshes_authoritative_selectors_for_non_ci_profile():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 4.3.2, ID 42)",
            "LABELS_CLEAR",
            "LABEL 0: Builtin",
            "PROFILES_CLEAR",
            "PROFILE 0: Apple TV",
            "PROFILE 1: Kaleidescape",
            "CURRENT_PRESET 0",
            "CURRENT_PROFILE 0",
            "META_PRESET_LOADED 2",
            "CURRENT_PRESET 0",
            "CURRENT_PROFILE 1",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.wait_for(_wait_for(lambda: client.state.source == "Kaleidescape"), timeout=1)

    assert client.state.current_preset_index == 0
    assert client.state.current_source_index == 1
    assert client.state.source == "Kaleidescape"
    assert "get_current_preset" in transport.sent
    assert "get_current_profile" in transport.sent

    await client.stop()


@pytest.mark.asyncio
async def test_altitude_ci_meta_preset_loaded_refreshes_current_source_authoritatively():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 5.3.0pre3+#+, ID 19923109)",
            "IDENTS with_tsf,altitude_ci,decoder_dolby",
            "CURRENT_PRESET 3",
            "CURRENT_PROFILE 0",
            "PROFILES_CLEAR",
            "PROFILE 0: AppleTV",
            "PROFILE 3: Plex",
            "META_PRESET_LOADED 3",
            "CURRENT_PRESET 3",
            "CURRENT_PROFILE 3",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await client.wait_synced(timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.source == "Plex"), timeout=1)
        assert client.state.current_preset_index == 3
        assert client.state.current_source_index == 3
        assert client.state.source == "Plex"
        assert "get_current_preset" in transport.sent
        assert "get_current_profile" in transport.sent
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_sync_keeps_valid_current_source_when_bootstrap_emits_profile_minus_one():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 5.3.0pre3+#+, ID 19923109)",
            "IDENTS with_tsf,altitude_ci,decoder_dolby",
            "CURRENT_PRESET 3",
            "SOURCE 0",
            "META_PRESET_LOADED 0",
            "PROFILE -1",
            "CURRENT_PRESET 3",
            "CURRENT_PROFILE 0",
            "LABELS_CLEAR",
            "LABEL 3: 9.1.6 Infra Config",
            "PROFILES_CLEAR",
            "PROFILE 0: AppleTV",
            "PROFILE 1: Kscape",
            "PROFILE 2: Xbox",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await client.wait_synced(timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.preset == "9.1.6 Infra Config"), timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.source == "AppleTV"), timeout=1)

        assert client.state.current_source_index == 0
        assert client.state.source == "AppleTV"
        assert client.state.current_preset_index == 3
        assert client.state.preset == "9.1.6 Infra Config"
        assert client.state.sources == {0: "AppleTV", 1: "Kscape", 2: "Xbox"}
        assert "get_current_preset" in transport.sent
        assert "get_current_profile" in transport.sent
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_current_indices_backfill_names_when_catalog_arrives_later():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 4.3.2, ID 2)",
            "CURRENT_PRESET 3",
            "CURRENT_PROFILE 4",
            "LABELS_CLEAR",
            "PROFILES_CLEAR",
            "LABEL 3: Cinema",
            "PROFILE 4: Shield",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await client.wait_synced(timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.preset == "Cinema"), timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.source == "Shield"), timeout=1)
        assert client.state.preset == "Cinema"
        assert client.state.source == "Shield"
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_sync_uses_optsource_entries_as_source_catalog():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 5.3.0pre3+#+, ID 19923109)",
            "CURRENT_PRESET 3",
            "CURRENT_PROFILE 0",
            "LABELS_CLEAR",
            "LABEL 3: 9.1.6 Infra Config",
            "PROFILES_CLEAR",
            "SOURCES_CHANGED",
            "OPTSOURCE 0 AppleTV OK",
            "OPTSOURCE 1 Kscape OK",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await client.wait_synced(timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.source == "AppleTV"), timeout=1)
        assert client.state.current_source_index == 0
        assert client.state.source == "AppleTV"
        assert client.state.sources == {0: "AppleTV", 1: "Kscape"}
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_sync_ignores_source_message_as_current_source_index():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 5.3.0pre3+#+, ID 19923109)",
            "CURRENT_PRESET 1",
            "PROFILES_CLEAR",
            "PROFILE 0: AppleTV",
            "CURRENT_PROFILE 0",
            "SOURCE 0",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await client.wait_synced(timeout=1)
        assert client.state.current_source_index == 0
        assert client.state.source == "AppleTV"
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_current_profile_remains_authoritative_when_source_message_disagrees():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 4.4.3, ID 10487582)",
            "CURRENT_PRESET 1",
            "PROFILES_CLEAR",
            "PROFILE 0: Kaleidescape",
            "PROFILE 1: Apple TV",
            "CURRENT_PROFILE 1",
            "SOURCE 0",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await client.wait_synced(timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.source == "Apple TV"), timeout=1)
        assert client.state.current_source_index == 1
        assert client.state.source == "Apple TV"
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_source_set_queries_current_profile_after_command():
    transport = FakeTransport(incoming_lines=[*synced_lines(source="Kaleidescape")])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.sources = {0: "Kaleidescape", 1: "Apple TV"}
    client.state.current_source_index = 0
    client.state.source = "Kaleidescape"

    transport.push("CURRENT_PROFILE 1")
    await client.source_set(1)
    await asyncio.wait_for(_wait_for(lambda: client.state.source == "Apple TV"), timeout=1)

    source_commands = transport.sent[3:]
    assert source_commands[0] == "profile 1"
    assert source_commands.count("get_current_profile") >= 1
    assert client.state.current_source_index == 1
    assert client.state.source == "Apple TV"

    await client.stop()


@pytest.mark.asyncio
async def test_source_set_polls_until_current_profile_converges():
    transport = FakeTransport(incoming_lines=[*synced_lines(source="Apple TV")])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.1,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.sources = {0: "Kaleidescape", 1: "Apple TV"}
    client.state.current_source_index = 1
    client.state.source = "Apple TV"

    set_task = asyncio.create_task(client.source_set(0))
    await asyncio.sleep(0)
    transport.push("CURRENT_PROFILE 1")
    await asyncio.sleep(0)
    transport.push("CURRENT_PROFILE 0")
    await set_task
    await asyncio.wait_for(_wait_for(lambda: client.state.source == "Kaleidescape"), timeout=1)

    source_commands = transport.sent[3:]
    assert source_commands[0] == "profile 0"
    assert source_commands.count("profile 0") >= 2
    assert source_commands.count("get_current_profile") >= 2
    assert client.state.current_source_index == 0
    assert client.state.source == "Kaleidescape"

    await client.stop()


@pytest.mark.asyncio
async def test_source_set_raises_when_current_profile_does_not_converge():
    transport = FakeTransport(incoming_lines=[*synced_lines(source="Apple TV")])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.01,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.sources = {0: "Kaleidescape", 1: "Apple TV"}
    client.state.current_source_index = 1
    client.state.source = "Apple TV"

    with pytest.raises(CommandConvergenceTimeoutError, match="source 0"):
        await client.source_set(0)

    assert "profile 0" in transport.sent
    assert "get_current_profile" in transport.sent

    await client.stop()


@pytest.mark.asyncio
async def test_preset_set_queries_current_preset_after_command():
    transport = FakeTransport(incoming_lines=[*synced_lines(preset="Builtin")])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.presets = {0: "Builtin", 1: "MLP"}
    client.state.current_preset_index = 0
    client.state.preset = "Builtin"

    set_task = asyncio.create_task(client.preset_set(1))
    await asyncio.sleep(0)
    transport.push("CURRENT_PRESET 1")
    await set_task
    await asyncio.wait_for(_wait_for(lambda: client.state.preset == "MLP"), timeout=1)

    preset_commands = transport.sent[3:]
    assert preset_commands[0] == "loadp 1"
    assert preset_commands.count("loadp 1") == 1
    assert "get_current_preset" in preset_commands
    assert client.state.current_preset_index == 1
    assert client.state.preset == "MLP"

    await client.stop()


@pytest.mark.asyncio
async def test_preset_set_retries_readback_without_repeating_load_command():
    transport = FakeTransport(incoming_lines=[*synced_lines(preset="Builtin")])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.1,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.presets = {0: "Builtin", 1: "MLP"}
    client.state.current_preset_index = 0
    client.state.preset = "Builtin"

    set_task = asyncio.create_task(client.preset_set(1))
    await asyncio.sleep(0)
    transport.push("CURRENT_PRESET 0")
    await asyncio.sleep(0)
    transport.push("CURRENT_PRESET 1")
    await set_task

    preset_commands = transport.sent[3:]
    assert preset_commands.count("loadp 1") == 1
    assert preset_commands.count("get_current_preset") >= 2
    assert client.state.current_preset_index == 1
    assert client.state.preset == "MLP"

    await client.stop()


@pytest.mark.asyncio
async def test_preset_set_timeout_does_not_repeat_load_command():
    transport = FakeTransport(incoming_lines=[*synced_lines(preset="Builtin")])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.01,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.presets = {0: "Builtin", 1: "MLP"}
    client.state.current_preset_index = 0
    client.state.preset = "Builtin"

    with pytest.raises(CommandConvergenceTimeoutError, match="preset 1"):
        await client.preset_set(1)

    preset_commands = transport.sent[3:]
    assert preset_commands.count("loadp 1") == 1
    assert "get_current_preset" in preset_commands

    await client.stop()


@pytest.mark.asyncio
async def test_upmixer_set_queries_current_upmixer_after_command():
    transport = FakeTransport(incoming_lines=[*synced_lines()])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.upmixer = "none"

    transport.push("UPMIXER dolby")
    await client.upmixer_set(const.UpmixerMode.MODE_DOLBY)

    upmixer_commands = transport.sent[3:]
    assert upmixer_commands[0] == "upmixer dolby"
    assert upmixer_commands.count("upmixer dolby") == 1
    assert "upmixer" in upmixer_commands
    assert client.state.upmixer == "dolby"

    await client.stop()


@pytest.mark.asyncio
async def test_upmixer_set_retries_readback_without_repeating_set_command():
    # The processor's readback right after a set can race the change and
    # answer with the PRE-change mode before it answers with the new one
    # (measured directly against a real unit). upmixer_set() must poll
    # rather than trust a single readback.
    transport = FakeTransport(incoming_lines=[*synced_lines()])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.1,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.upmixer = "none"

    set_task = asyncio.create_task(client.upmixer_set(const.UpmixerMode.MODE_DTS))
    await asyncio.sleep(0)
    transport.push("UPMIXER none")
    await asyncio.sleep(0)
    transport.push("UPMIXER dts")
    await set_task

    upmixer_commands = transport.sent[3:]
    assert upmixer_commands.count("upmixer dts") == 1
    assert upmixer_commands.count("upmixer") >= 2
    assert client.state.upmixer == "dts"

    await client.stop()


@pytest.mark.asyncio
async def test_upmixer_set_timeout_does_not_repeat_set_command():
    transport = FakeTransport(incoming_lines=[*synced_lines()])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.01,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.upmixer = "none"

    with pytest.raises(CommandConvergenceTimeoutError, match="upmixer dts"):
        await client.upmixer_set(const.UpmixerMode.MODE_DTS)

    upmixer_commands = transport.sent[3:]
    assert upmixer_commands.count("upmixer dts") == 1
    assert "upmixer" in upmixer_commands

    await client.stop()


@pytest.mark.asyncio
async def test_upmixer_set_converges_on_bare_mode_name_reply():
    # Some firmware answers an "upmixer" query with a bare mode name (e.g.
    # "native") instead of the documented "UPMIXER native". upmixer_set()
    # must still converge once the normalizer recognizes that quirk.
    transport = FakeTransport(incoming_lines=[*synced_lines()])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    client.state.upmixer = "none"

    transport.push("native")
    await client.upmixer_set(const.UpmixerMode.MODE_NATIVE)

    assert client.state.upmixer == "native"

    await client.stop()


@pytest.mark.asyncio
async def test_sync_preserves_non_generic_source_name_when_optsource_is_generic():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 5.3.0pre3+#+, ID 19923109)",
            "CURRENT_PRESET 1",
            "CURRENT_PROFILE 0",
            "PROFILES_CLEAR",
            "PROFILE 0: AppleTV",
            "OPTSOURCE 0 Source 1",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await client.wait_synced(timeout=1)
        await asyncio.wait_for(_wait_for(lambda: client.state.source == "AppleTV"), timeout=1)
        assert client.state.sources[0] == "AppleTV"
        assert client.state.source == "AppleTV"
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_callback_exception_is_isolated():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    def broken_callback(event, message):
        raise RuntimeError("boom")

    client.register_callback(broken_callback)

    await client.start()
    await client.wait_synced(timeout=1)

    assert client.connected
    assert client.state.synced

    await client.stop()


@pytest.mark.asyncio
async def test_reconnect_uses_backoff_until_success():
    sleep_calls = []

    async def fake_sleep(delay):
        sleep_calls.append(delay)

    first = FakeTransport(incoming_lines=synced_lines(device_id="1") + [None])
    failing = FakeTransport(connect_exception=ConnectionFailedError(OSError("network down")))
    second = FakeTransport(incoming_lines=synced_lines(version="4.3.3", device_id="2", preset="Movie", source="Blu-ray"))

    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([first, failing, second]),
        read_timeout=0.01,
        reconnect_initial_backoff=0.1,
        reconnect_max_backoff=0.4,
        reconnect_jitter=0.0,
        sleep_func=fake_sleep,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    await asyncio.wait_for(_wait_for(lambda: client.state.id == "2"), timeout=1)

    assert sleep_calls == [0.1]
    assert client.state.version == "4.3.3"
    assert client.state.preset == "Movie"
    assert client.state.source == "Blu-ray"
    assert client.runtime.transport is TransportState.CONNECTED
    assert client.runtime.sync is SyncState.SYNCED
    assert client.runtime.control is ControlHealth.AVAILABLE
    assert client.runtime.power is PowerState.READY
    assert client.runtime.last_error is not None
    assert client.runtime.last_error.kind is ConnectionErrorKind.CONNECTION_FAILED

    await client.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failed_command",
    ["id py-trinnov-altitude", "get_current_state", "upmixer"],
)
async def test_bootstrap_failure_is_clean_and_retryable(failed_command):
    failed = BootstrapFailureTransport(
        fail_on=failed_command,
        error=NotConnectedError("peer reset during bootstrap"),
    )
    recovered = FakeTransport(incoming_lines=synced_lines(device_id="2"))
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([failed, recovered]),
        auto_reconnect=False,
    )

    with pytest.raises(ConnectionFailedError):
        await client.start()

    assert failed.close_calls == 1
    assert client.connected is False
    assert client.runtime.transport is TransportState.DISCONNECTED
    assert client.runtime.sync is SyncState.UNSYNCED
    assert client.runtime.control is ControlHealth.UNAVAILABLE
    assert client._listen_task is None

    await client.start()
    await client.wait_synced(timeout=1)

    assert client.state.id == "2"
    assert client.runtime.transport is TransportState.CONNECTED
    assert client.runtime.sync is SyncState.SYNCED
    assert client.runtime.control is ControlHealth.AVAILABLE
    await client.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [NotConnectedError("reset"), OSError("broken pipe"), TimeoutError()],
)
async def test_bootstrap_normalizes_expected_connection_failures(error):
    failed = BootstrapFailureTransport(fail_on="get_current_state", error=error)
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([failed]),
    )

    with pytest.raises(ConnectionFailedError) as raised:
        await client.start()

    assert raised.value.__cause__ is error
    assert failed.close_calls == 1
    assert client.connected is False


@pytest.mark.asyncio
async def test_reconnect_survives_bootstrap_failure_without_replacing_listener():
    first = FakeTransport(incoming_lines=synced_lines(device_id="1") + [None])
    failed = BootstrapFailureTransport(
        fail_on="get_current_state",
        error=NotConnectedError("peer reset during bootstrap"),
    )
    recovered = FakeTransport(incoming_lines=synced_lines(device_id="2"))
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([first, failed, recovered]),
        read_timeout=0.01,
        reconnect_initial_backoff=0.01,
        reconnect_max_backoff=0.01,
        reconnect_jitter=0.0,
    )

    await client.start()
    listener = client._listen_task
    await asyncio.wait_for(_wait_for(lambda: client.state.id == "2"), timeout=1)

    assert failed.close_calls == 1
    assert client._listen_task is listener
    assert listener is not None
    assert not listener.done()
    assert client.runtime.transport is TransportState.CONNECTED
    assert client.runtime.sync is SyncState.SYNCED
    assert client.runtime.control is ControlHealth.AVAILABLE
    assert client.runtime.power is PowerState.READY
    await client.stop()


@pytest.mark.asyncio
async def test_reconnect_stops_when_auto_reconnect_disabled():
    transport = FakeTransport(incoming_lines=synced_lines() + [None])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        auto_reconnect=False,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    await asyncio.wait_for(_wait_for(lambda: not client.connected), timeout=1)

    assert client.connected is False
    assert client.runtime.transport is TransportState.DISCONNECTED
    assert client.runtime.sync is SyncState.UNSYNCED
    assert client.runtime.control is ControlHealth.UNAVAILABLE
    assert client.runtime.last_error is not None
    assert client.runtime.last_error.kind is ConnectionErrorKind.NOT_CONNECTED

    await client.stop()


@pytest.mark.asyncio
async def test_liveness_probe_reconnects_on_half_open_connection():
    # A half-open / wedged link: synced, then silent forever with no EOF or error.
    # The old behavior looped on read timeouts indefinitely; the liveness probe
    # must now detect the dead link and reconnect.
    async def fake_sleep(delay):
        return None

    first = FakeTransport(incoming_lines=synced_lines(device_id="1"))
    # The reconnected link answers probes so it stays up (no further reconnects).
    second = ProbeRespondingTransport(incoming_lines=synced_lines(version="4.3.3", device_id="2"))

    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([first, second]),
        read_timeout=0.02,
        heartbeat_interval=0.05,
        heartbeat_timeout=0.05,
        reconnect_initial_backoff=0.0,
        reconnect_jitter=0.0,
        sleep_func=fake_sleep,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    await asyncio.wait_for(_wait_for(lambda: client.state.id == "2"), timeout=2)

    # A probe (beyond the bootstrap get_current_state) was attempted on the dead link.
    assert first.sent.count("get_current_state") >= 2
    assert second.connect_calls == 1
    assert client.runtime.transport is TransportState.CONNECTED
    assert client.runtime.sync is SyncState.SYNCED
    assert client.runtime.control is ControlHealth.AVAILABLE
    assert client.state.version == "4.3.3"

    await client.stop()


@pytest.mark.asyncio
async def test_liveness_probe_send_timeout_reconnects():
    # If the probe write itself times out, the listener must reconnect instead
    # of exiting and leaving runtime state stuck at "connected".
    async def fake_sleep(delay):
        return None

    first = ProbeSendTimeoutTransport(incoming_lines=synced_lines(device_id="1"))
    second = ProbeRespondingTransport(incoming_lines=synced_lines(version="4.3.3", device_id="2"))

    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([first, second]),
        read_timeout=0.02,
        heartbeat_interval=0.05,
        heartbeat_timeout=0.05,
        reconnect_initial_backoff=0.0,
        reconnect_jitter=0.0,
        sleep_func=fake_sleep,
    )

    try:
        await client.start()
        await client.wait_synced(timeout=1)

        await asyncio.wait_for(
            _wait_for(lambda: client.state.id == "2" and client.runtime.sync is SyncState.SYNCED),
            timeout=2,
        )

        assert first.probe_send_timeouts == 1
        assert first.close_calls == 1
        assert second.connect_calls == 1
        assert client.runtime.transport is TransportState.CONNECTED
        assert client.runtime.sync is SyncState.SYNCED
        assert client.runtime.control is ControlHealth.AVAILABLE
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_liveness_probe_keeps_healthy_idle_link_connected():
    # An idle but healthy link answers probes and must never be reconnected.
    transport = ProbeRespondingTransport(incoming_lines=synced_lines(device_id="1"))
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.02,
        heartbeat_interval=0.05,
        heartbeat_timeout=0.05,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.sleep(0.25)

    assert transport.sent.count("get_current_state") >= 2  # probes were sent
    assert transport.connect_calls == 1  # but the link never reconnected
    assert client.connected
    assert client.state.id == "1"

    await client.stop()


@pytest.mark.asyncio
async def test_liveness_disabled_preserves_legacy_idle_behavior():
    # With heartbeat disabled, a silent link is left alone (historical behavior).
    first = FakeTransport(incoming_lines=synced_lines(device_id="1"))
    second = FakeTransport(incoming_lines=synced_lines(device_id="2"))
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([first, second]),
        read_timeout=0.02,
        heartbeat_interval=None,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.sleep(0.15)

    assert first.sent.count("get_current_state") == 1  # only the bootstrap call
    assert second.connect_calls == 0
    assert client.connected
    assert client.state.id == "1"

    await client.stop()


@pytest.mark.asyncio
async def test_periodic_reconcile_repairs_missed_source_update_during_traffic():
    transport = ReconcileRespondingTransport(
        incoming_lines=[
            *synced_lines(source="Apple TV"),
            "PROFILE 1: Kaleidescape",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        heartbeat_interval=None,
        reconcile_interval=0.02,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    assert client.state.source == "Apple TV"

    async def send_unrelated_traffic() -> None:
        deadline = asyncio.get_running_loop().time() + 0.1
        while asyncio.get_running_loop().time() < deadline:
            transport.push("VOLUME -40.0")
            await asyncio.sleep(0.005)

    chatter = asyncio.create_task(send_unrelated_traffic())
    await asyncio.wait_for(_wait_for(lambda: client.state.source == "Kaleidescape"), timeout=1)
    await chatter

    assert transport.sent.count("get_current_state") >= 2
    await client.stop()


@pytest.mark.asyncio
async def test_periodic_reconcile_continues_after_transient_send_failure():
    transport = ReconcileSendFailureTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        heartbeat_interval=None,
        reconcile_interval=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.wait_for(_wait_for(lambda: transport.reconcile_attempts >= 2), timeout=1)

    assert client._reconcile_task is not None
    assert not client._reconcile_task.done()
    assert transport.sent.count("get_current_state") >= 2
    await client.stop()


def test_reconcile_interval_must_be_positive_or_disabled():
    with pytest.raises(ValueError, match="reconcile_interval"):
        TrinnovAltitudeClient(host="unused", reconcile_interval=0)

    client = TrinnovAltitudeClient(host="unused", reconcile_interval=None)
    assert client.reconcile_interval is None


@pytest.mark.asyncio
async def test_initial_connection_failure_updates_runtime():
    transport = FakeTransport(connect_exception=ConnectionFailedError(OSError("connection refused")))
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    with pytest.raises(ConnectionFailedError):
        await client.start()

    assert client.runtime.transport is TransportState.DISCONNECTED
    assert client.runtime.sync is SyncState.UNSYNCED
    assert client.runtime.control is ControlHealth.UNAVAILABLE
    assert client.runtime.power is PowerState.UNKNOWN
    assert client.runtime.last_error is not None
    assert client.runtime.last_error.kind is ConnectionErrorKind.CONNECTION_FAILED


@pytest.mark.asyncio
async def test_background_session_retries_cold_start_and_unsynced_connections(monkeypatch):
    failed = FakeTransport(connect_exception=TimeoutError())
    silent = FakeTransport()
    ready = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        mac="00:11:22:33:44:55",
        transport_factory=FakeTransportFactory([failed, silent, ready]),
        bootstrap_sync_timeout=0.02,
        read_timeout=None,
        heartbeat_interval=None,
        reconnect_initial_backoff=0.0,
    )
    monkeypatch.setattr("trinnov_altitude.client.send_magic_packet", lambda *args, **kwargs: pytest.fail("unsolicited wake"))
    updates = []
    client.register_adapter_callback(AltitudeStateAdapter(), lambda snapshot, *_: updates.append(snapshot))

    await client.start(background=True)
    await client.start(background=True)
    try:
        await client.wait_synced(timeout=1)
        assert failed.connect_calls == silent.connect_calls == ready.connect_calls == 1
        assert silent.close_calls == 1
        assert any(
            snapshot.runtime.power is PowerState.UNKNOWN
            and snapshot.runtime.transport is TransportState.DISCONNECTED
            and snapshot.runtime.last_error is not None
            and snapshot.runtime.last_error.kind is ConnectionErrorKind.CONNECTION_TIMEOUT
            for snapshot in updates
        )
        assert all(not snapshot.synced or snapshot.runtime.control is ControlHealth.AVAILABLE for snapshot in updates)
        assert updates[-1].runtime.power is PowerState.READY
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_background_wake_retries_and_expires_without_bootstrap(monkeypatch):
    sent = []
    retry_paused = asyncio.Event()
    client = TrinnovAltitudeClient(
        host="unused",
        mac="00:11:22:33:44:55",
        transport_factory=lambda: FakeTransport(connect_exception=TimeoutError()),
        reconnect_initial_backoff=1.0,
        sleep_func=lambda _: retry_paused.wait(),
        wake_timeout=0.08,
    )
    monkeypatch.setattr(client, "WAKE_RETRY_INTERVAL", 0.01)
    monkeypatch.setattr("trinnov_altitude.client.send_magic_packet", lambda mac, **kwargs: sent.append(mac))

    await client.start(background=True)
    try:
        await asyncio.wait_for(_wait_for(lambda: client.runtime.last_error is not None), timeout=1)
        assert not sent
        await client.wake()
        await client.wake()
        assert sent == ["00:11:22:33:44:55"]
        assert client.runtime.power is PowerState.WAKING
        await asyncio.wait_for(_wait_for(lambda: client.runtime.power is PowerState.UNKNOWN), timeout=1)
        assert len(sent) >= 2
        assert client.runtime.last_error is not None
        assert client.runtime.last_error.kind is ConnectionErrorKind.WAKE_TIMEOUT
        assert client._wake_timer is None
        await client.wake()
        assert client.runtime.power is PowerState.WAKING
    finally:
        await client.stop()
    assert client._wake_timer is None
    assert client.runtime.power is PowerState.UNKNOWN


@pytest.mark.asyncio
async def test_power_on_marks_waking_without_claiming_connected(monkeypatch):
    sent = []
    client = TrinnovAltitudeClient(host="unused", mac="00:11:22:33:44:55")

    monkeypatch.setattr("trinnov_altitude.client.send_magic_packet", lambda mac, **kwargs: sent.append(mac))

    client.power_on()

    assert sent == ["00:11:22:33:44:55"]
    assert client.runtime.power is PowerState.WAKING
    assert client.runtime.transport is TransportState.DISCONNECTED
    assert client.runtime.control is ControlHealth.UNAVAILABLE


@pytest.mark.asyncio
async def test_power_on_does_not_downgrade_synced_connection(monkeypatch):
    sent = []
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        mac="00:11:22:33:44:55",
        transport_factory=FakeTransportFactory([transport]),
    )

    monkeypatch.setattr("trinnov_altitude.client.send_magic_packet", lambda mac, **kwargs: sent.append(mac))

    await client.start()
    await client.wait_synced(timeout=1)

    client.power_on()

    assert sent == []
    assert client.runtime.transport is TransportState.CONNECTED
    assert client.runtime.sync is SyncState.SYNCED
    assert client.runtime.control is ControlHealth.AVAILABLE
    assert client.runtime.power is PowerState.READY

    await client.stop()


@pytest.mark.asyncio
async def test_power_off_survives_trailing_messages_and_disconnect():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        auto_reconnect=False,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    shutdown = asyncio.create_task(client.power_off())
    await asyncio.wait_for(_wait_for(lambda: "power_off_SECURED_FHZMCH48FE" in transport.sent), timeout=1)
    transport.push("OK")
    await shutdown

    transport.push("VOLUME -41.0")
    await asyncio.wait_for(_wait_for(lambda: client.state.volume == -41.0), timeout=1)

    assert client.runtime.power is PowerState.OFF
    assert client.runtime.control is ControlHealth.UNAVAILABLE

    transport.push(None)
    await asyncio.wait_for(_wait_for(lambda: not client.connected), timeout=1)

    assert client.runtime.power is PowerState.OFF
    await client.stop()


@pytest.mark.asyncio
async def test_successful_reconnect_moves_commanded_off_to_ready():
    first = FakeTransport(incoming_lines=synced_lines() + [None])
    second = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([first, second]),
        reconnect_initial_backoff=0.0,
        reconnect_jitter=0.0,
    )
    client.runtime = client.runtime.with_changes(power=PowerState.OFF)

    await client.start()
    await client.wait_synced(timeout=1)

    assert client.runtime.power is PowerState.READY
    await client.stop()


@pytest.mark.asyncio
async def test_adapter_callback_emits_runtime_deltas():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )
    adapter = AltitudeStateAdapter()
    updates = []

    client.register_adapter_callback(adapter, lambda snapshot, deltas, events: updates.append((snapshot, deltas, events)))

    await client.start()
    await client.wait_synced(timeout=1)

    changed_fields = {delta.field for _, deltas, _ in updates for delta in deltas}
    event_kinds = {event.kind for _, _, events in updates for event in events}

    assert "runtime" in changed_fields
    assert "transport_changed" in event_kinds
    assert updates[-1][0].runtime.control is ControlHealth.AVAILABLE

    await client.stop()


@pytest.mark.asyncio
async def test_adapter_callback_never_exposes_partial_catalog_refreshes():
    transport = FakeTransport(incoming_lines=synced_lines(preset="Action", source="Apple TV"))
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        heartbeat_interval=None,
        reconcile_interval=None,
    )
    adapter = AltitudeStateAdapter()
    snapshots = []
    client.register_adapter_callback(adapter, lambda snapshot, _deltas, _events: snapshots.append(snapshot))

    await client.start()
    await client.wait_synced(timeout=1)
    stable = (client.snapshot.preset, client.snapshot.presets, client.snapshot.source, client.snapshot.sources)
    snapshots.clear()

    for line in (
        "LABELS_CLEAR",
        "LABEL 0: Action",
        "CURRENT_PRESET 0",
        "PROFILES_CLEAR",
        "PROFILE 0: Apple TV",
        "BASS_MANAGEMENT 1",
    ):
        transport.push(line)

    await asyncio.sleep(0.05)

    assert snapshots
    assert {(snapshot.preset, snapshot.presets, snapshot.source, snapshot.sources) for snapshot in snapshots} == {stable}

    await client.stop()


@pytest.mark.asyncio
async def test_altitude_ci_startup_noise_does_not_count_as_unknown():
    transport = FakeTransport(
        incoming_lines=[
            "Welcome on Trinnov Optimizer (Version 5.3.0pre3+#+, ID 19923109)",
            "IDENTS with_tsf,altitude_ci,decoder_dolby",
            "SOURCES_CHANGED",
            "OPTSOURCE 0 Source 1",
            "SOURCE 0",
            "CURRENT_SOURCE_FORMAT_NAME Trinnov narrow",
            "CURRENT_SOURCE_CHANNELS_ORDER_IS_DCI 0",
            "CURRENT_SOURCE_CHANNELS_ORDER L-R-C-Ls-Rs-Lrs-Rrs-Lw-Rw-Ltf-Rtf-Ltm-Rtm-Ltr-Rtr-LFE",
            "META_PRESET_LOADED 0",
            "START_RUNNING",
            "CALIBRATION_DONE",
            "REMAPPING_MODE none",
            "VOLUME -50.000000",
            "MON_VOL -50.0",
            "DISPLAY_VOLUME -50.0",
            "MON_REMOTE_SPKER_MAIN -1",
            "MON_REMOTE_SPKER_ALT1 -1",
            "MON_REMOTE_SPKER_ALT2 -1",
            "MON_REMOTE_MAINSRC1 -1",
            "AUDIOSYNC_STATUS 1",
            "DECODER NONAUDIO 0 PLAYABLE 1 DECODER PCM UPMIXER none",
            "AUDIOSYNC Master",
        ]
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    try:
        await asyncio.sleep(0.1)
        assert client.unknown_message_count == 0
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_stop_swallows_not_connected_during_transport_close():
    transport = CloseRaisesNotConnectedTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await client.stop()

    assert transport.close_calls == 1


@pytest.mark.asyncio
async def test_command_wait_for_ack_returns_ok_message():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    async def push_ack():
        await asyncio.sleep(0)
        transport.push("OK")

    asyncio.create_task(push_ack())
    ack = await client.command("volume -20", wait_for_ack=True, ack_timeout=0.5)

    assert ack is not None
    assert transport.sent[-1] == "volume -20"

    await client.stop()


@pytest.mark.asyncio
async def test_command_wait_for_ack_raises_on_error_message():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    async def push_error():
        await asyncio.sleep(0)
        transport.push("ERROR: invalid command")

    asyncio.create_task(push_error())

    with pytest.raises(CommandRejectedError):
        await client.command("bad", wait_for_ack=True, ack_timeout=0.5)

    await client.stop()


@pytest.mark.asyncio
async def test_command_wait_for_ack_timeout_does_not_leak_waiters():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    with pytest.raises(asyncio.TimeoutError):
        await client.command("volume -10", wait_for_ack=True, ack_timeout=0.01)

    assert len(client._ack_waiters) == 0

    await client.stop()


@pytest.mark.asyncio
async def test_source_set_by_name_raises_for_unknown_source():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    with pytest.raises(ValueError, match="Unknown source name"):
        await client.source_set_by_name("Not A Source")

    await client.stop()


@pytest.mark.asyncio
async def test_volume_percentage_set_validates_bounds():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    with pytest.raises(ValueError, match="between 0 and 100"):
        await client.volume_percentage_set(101)

    await client.volume_percentage_set(50)

    assert "volume -50.0" in transport.sent
    assert "send volume" in transport.sent

    await client.stop()


@pytest.mark.asyncio
async def test_volume_set_sends_once_and_requests_volume_readback():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.1,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    client.state.volume = -22.0

    await client.volume_set(-15.0)

    commands = transport.sent[3:]
    assert commands[0] == "volume -15.0"
    assert commands.count("volume -15.0") == 1
    assert commands.count("send volume") == 1

    await client.stop()


@pytest.mark.asyncio
async def test_volume_set_does_not_fail_when_readback_lags():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.01,
        selector_convergence_interval=0.0,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    client.state.volume = -22.0

    await client.volume_set(-15.0)

    commands = transport.sent[3:]
    assert commands.count("volume -15.0") == 1
    assert "send volume" in commands

    await client.stop()


@pytest.mark.asyncio
async def test_protocol_helper_commands_emit_expected_lines():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)

    await client.preset_label_get(2)
    await client.presets_get_all()
    await client.source_name_get(1)
    await client.state_get_current()
    await client.change_page(1)
    await client.optimization_toggle()
    await client.remapping_mode_set(const.RemappingMode.MODE_AUTOROUTE)
    await client.bye()

    assert "get_label 2" in transport.sent
    assert "get_all_label" in transport.sent
    assert "get_profile_name 1" in transport.sent
    assert "get_current_state" in transport.sent
    assert "change_page 1" in transport.sent
    assert "quick_optimized 2" in transport.sent
    assert "remapping_mode autoroute" in transport.sent
    assert "bye" in transport.sent

    await client.stop()


@pytest.mark.asyncio
async def test_register_adapter_callback_emits_initial_and_change_events():
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )
    adapter = AltitudeStateAdapter()
    received: list[tuple[object, object, object]] = []

    def on_adapter(snapshot, deltas, events):
        received.append((snapshot, deltas, events))

    handle = client.register_adapter_callback(adapter, on_adapter)

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.sleep(0.01)

    assert received
    initial_events = received[0][2]
    assert initial_events
    assert initial_events[0].kind == "initial"

    transport.push("VOLUME -22.0")
    await asyncio.sleep(0.01)

    assert any(any(event.kind == "volume_changed" for event in events) for _, _, events in received[1:])

    client.deregister_adapter_callback(handle)
    await client.stop()


@pytest.mark.asyncio
async def test_unknown_messages_are_counted_and_sampled():
    transport = FakeTransport(incoming_lines=synced_lines() + ["UNRECOGNIZED_EVENT foo bar"])
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.sleep(0.01)

    assert client.unknown_message_count == 1
    assert client.recent_unknown_messages[-1] == "UNRECOGNIZED_EVENT foo bar"

    await client.stop()


@pytest.mark.asyncio
async def test_unknown_message_credentials_are_redacted(caplog):
    secret = "do-not-log-this"
    transport = FakeTransport(
        incoming_lines=synced_lines() + [f'NETSTATUS WLAN AP_PASSWORD "{secret}" WPA_PSK unquoted-secret']
    )
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
    )

    await client.start()
    await client.wait_synced(timeout=1)
    await asyncio.sleep(0.01)

    sample = client.recent_unknown_messages[-1]
    assert sample == ('NETSTATUS WLAN AP_PASSWORD "<redacted>" WPA_PSK "<redacted>"')
    assert secret not in caplog.text
    assert "unquoted-secret" not in caplog.text

    await client.stop()


async def _wait_for(predicate):
    if predicate():
        return

    event = asyncio.Event()
    while not predicate():
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(event.wait(), timeout=0.01)


@pytest.mark.asyncio
async def test_cancelled_shutdown_retains_ack_and_wake_waits_for_disconnect(monkeypatch):
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        mac="00:11:22:33:44:55",
        transport_factory=FakeTransportFactory([transport]),
        auto_reconnect=False,
    )
    sent_wakes = []
    monkeypatch.setattr("trinnov_altitude.client.send_magic_packet", lambda mac, **kwargs: sent_wakes.append(mac))
    await client.start()
    await client.wait_synced(timeout=1)
    shutdown = asyncio.create_task(client.power_off())
    await asyncio.wait_for(_wait_for(lambda: "power_off_SECURED_FHZMCH48FE" in transport.sent), timeout=1)
    with pytest.raises(CommandRejectedError, match="shutdown is still completing"):
        client.power_on()
    shutdown.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shutdown
    transport.push("OK")
    await asyncio.wait_for(_wait_for(lambda: client.runtime.power is PowerState.OFF), timeout=1)
    wake = asyncio.create_task(client.wake(shutdown_timeout=1))
    transport.push("VOLUME -41.0")
    await asyncio.wait_for(_wait_for(lambda: client.state.volume == -41.0), timeout=1)
    assert client.runtime.power is PowerState.OFF
    assert not wake.done()
    assert not sent_wakes
    transport.push(None)
    await wake
    assert sent_wakes == ["00:11:22:33:44:55"]
    assert client.runtime.power is PowerState.WAKING
    await client.stop()


@pytest.mark.asyncio
async def test_wake_during_stuck_shutdown_times_out_without_claiming_ready(monkeypatch):
    transport = FakeTransport(incoming_lines=synced_lines())
    client = TrinnovAltitudeClient(
        host="unused",
        mac="00:11:22:33:44:55",
        transport_factory=FakeTransportFactory([transport]),
        auto_reconnect=False,
    )
    sent_wakes = []
    monkeypatch.setattr("trinnov_altitude.client.send_magic_packet", lambda mac, **kwargs: sent_wakes.append(mac))
    await client.start()
    await client.wait_synced(timeout=1)
    client._set_runtime(power=PowerState.OFF)
    with pytest.raises(CommandConvergenceTimeoutError, match="shutdown disconnect"):
        await client.wake(shutdown_timeout=0.01)
    assert client.runtime.power is PowerState.OFF
    assert not sent_wakes
    with pytest.raises(CommandRejectedError, match="shutdown is still completing"):
        client.power_on()
    await client.stop()


class UpmixerReadbackTransport(FakeTransport):
    """Answer queries only after the setting command; interleave unrelated pushes."""

    def __init__(self, final_reply):
        super().__init__(synced_lines())
        self.final_reply = final_reply
        self.setting_sent = False
        self.readbacks = 0

    async def send_line(self, line, timeout):
        await super().send_line(line, timeout)
        if line.startswith("upmixer "):
            self.setting_sent = True
        elif line == "upmixer" and self.setting_sent:
            self.readbacks += 1
            self.push("OK")
            self.push("VOLUME -25.0")
            self.push("DECODER NONAUDIO 0 PLAYABLE 1 DECODER PCM UPMIXER native")
            self.push("UPMIXER auto" if self.readbacks == 1 else self.final_reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["dolby", "DOLBY", "UPMIXER DOLBY", "upmixer dolby"])
async def test_upmixer_confirmation_uses_normalized_readback_not_ack_or_decoder(reply):
    transport = UpmixerReadbackTransport(reply)
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.5,
        selector_convergence_interval=0.001,
    )
    await client.start()
    try:
        await client.wait_synced(timeout=1)
        await client.upmixer_set(const.UpmixerMode.MODE_DOLBY)
        assert client.state.upmixer == "dolby"
        assert client.state.active_upmixer == "native"
        assert transport.readbacks >= 2
        assert transport.sent.count("upmixer dolby") == 1
        assert client.unknown_message_count == 0
        transport.push("RIAA_PHONO 0")
        await asyncio.wait_for(_wait_for(lambda: client.unknown_message_count == 1), 1)
        assert client.recent_unknown_messages == ("RIAA_PHONO 0",)
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_unfamiliar_upmixer_readback_is_retained_but_does_not_confirm_setting():
    transport = UpmixerReadbackTransport("UPMIXER dolby dolby")
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.03,
        selector_convergence_interval=0.001,
    )
    await client.start()
    try:
        await client.wait_synced(timeout=1)
        with pytest.raises(CommandConvergenceTimeoutError):
            await client.upmixer_set(const.UpmixerMode.MODE_DOLBY)
        assert client.state.upmixer == "dolby dolby"
        assert transport.sent.count("upmixer dolby") == 1
    finally:
        await client.stop()


class BlockedSelectorQueryTransport(FakeTransport):
    def __init__(self):
        super().__init__(synced_lines())
        self.block = False
        self.query_started = asyncio.Event()
        self.query_cancelled = False

    async def send_line(self, line, timeout):
        await super().send_line(line, timeout)
        if self.block and line in {"upmixer", "get_current_preset", "get_current_profile"}:
            self.query_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.query_cancelled = True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "value"), [("upmixer_set", const.UpmixerMode.MODE_DOLBY), ("preset_set", 2), ("source_set", 2)]
)
async def test_selector_deadline_bounds_blocked_query_io(method, value):
    transport = BlockedSelectorQueryTransport()
    client = TrinnovAltitudeClient(
        host="unused",
        transport_factory=FakeTransportFactory([transport]),
        read_timeout=0.01,
        selector_convergence_timeout=0.02,
    )
    await client.start()
    try:
        await client.wait_synced(timeout=1)
        transport.block = True
        with pytest.raises(CommandConvergenceTimeoutError):
            await asyncio.wait_for(getattr(client, method)(value), timeout=0.5)
        assert transport.query_cancelled
    finally:
        await client.stop()


@pytest.mark.asyncio
async def test_cancelled_upmixer_confirmation_does_not_leave_background_polling():
    transport = BlockedSelectorQueryTransport()
    client = TrinnovAltitudeClient(host="unused", transport_factory=FakeTransportFactory([transport]), read_timeout=0.01)
    await client.start()
    try:
        await client.wait_synced(timeout=1)
        transport.block = True
        task = asyncio.create_task(client.upmixer_set(const.UpmixerMode.MODE_DOLBY))
        await asyncio.wait_for(transport.query_started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        sent = list(transport.sent)
        await asyncio.sleep(0.02)
        assert transport.sent == sent
        assert transport.query_cancelled
    finally:
        await client.stop()


@pytest.mark.parametrize(
    ("argument", "value"),
    [
        ("selector_convergence_timeout", 0),
        ("selector_convergence_timeout", float("inf")),
        ("selector_convergence_timeout", float("nan")),
        ("selector_convergence_interval", -1),
        ("selector_convergence_interval", float("inf")),
        ("selector_convergence_interval", float("nan")),
    ],
)
def test_selector_polling_requires_finite_deadline_and_valid_interval(argument, value):
    with pytest.raises(ValueError, match=argument):
        TrinnovAltitudeClient("unused", **{argument: value})
