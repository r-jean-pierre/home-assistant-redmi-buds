"""Home Assistant integration tests with a simulated Bluetooth backend."""

import asyncio
import json
import logging
import threading
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.data_entry_flow import InvalidData
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.data_entry_flow import FlowManagerIndexView
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from custom_components.redmi_buds.mma.bluez import DiscoveryUnavailable, PairedDevice
from custom_components.redmi_buds.mma.client import BudsClient
from custom_components.redmi_buds.mma.protocol import (
    BudsError,
    ConnectionError,
    DeviceRejected,
    IncompatibleDevice,
    ProtocolError,
    RequestTimeout,
    UnsupportedTransport,
    WriteUnconfirmed,
)

from .ha_test_support import MockConfigEntry, async_fire_time_changed
from .support import ADDRESS, FakeSocket

DOMAIN = "redmi_buds"


@pytest.fixture
def snapshot():
    return BudsClient(ADDRESS, socket_factory=FakeSocket).read()


@pytest.fixture
def client(snapshot):
    client = MagicMock()
    client.read.return_value = snapshot
    client.probe.return_value = snapshot.info
    client.set_config.return_value = snapshot
    client.set_gesture.return_value = snapshot
    return client


async def setup(hass, client, options=None):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        title="Redmi Buds 6 Play",
        data={"address": ADDRESS, "channel": 6},
        options=options or {},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.redmi_buds.BudsClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def eid(hass, platform, key):
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{ADDRESS}_{key}")


async def test_setup_manual_refresh_entities_and_unload(hass, client):
    entry = await setup(hass, client)
    client.read.assert_not_called()
    assert hass.states.get(eid(hass, "sensor", "battery_left")).state == "unavailable"
    refresh = hass.states.get(eid(hass, "button", "refresh"))
    assert refresh.state != "unavailable"
    assert "device_class" not in refresh.attributes
    await hass.services.async_call(
        "button", "press", {"entity_id": eid(hass, "button", "refresh")}, blocking=True
    )
    assert hass.states.get(eid(hass, "sensor", "battery_left")).state == "100"
    assert hass.states.get(eid(hass, "binary_sensor", "charging_case")).state == "off"
    assert hass.states.get(eid(hass, "switch", "low_latency")).state == "on"
    assert hass.states.get(eid(hass, "select", "equalizer")).state == "bass"
    assert (
        hass.states.get(eid(hass, "select", "gesture_long_right")).state == "take_photo"
    )
    registry = er.async_get(hass)
    assert len(er.async_entries_for_config_entry(registry, entry.entry_id)) == 20
    for side in ("left", "right"):
        assert eid(hass, "sensor", f"gesture_long_{side}") is None
    assert await hass.config_entries.async_unload(entry.entry_id)
    client.close.assert_called_once()


async def test_offline_refresh_preserves_timestamp_marks_states_unavailable(
    hass, client
):
    entry = await setup(hass, client)
    coordinator = entry.runtime_data
    await coordinator.async_refresh()
    timestamp = hass.states.get(eid(hass, "sensor", "last_read")).state
    client.read.side_effect = ConnectionError("offline")
    client.read.reset_mock()
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": eid(hass, "button", "refresh")},
            blocking=True,
        )
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "refresh_failed"
    client.read.assert_called_once()
    assert hass.states.get(eid(hass, "sensor", "battery_left")).state == "unavailable"
    assert hass.states.get(eid(hass, "sensor", "last_read")).state == timestamp
    assert hass.states.get(eid(hass, "button", "refresh")).state != "unavailable"


async def test_refresh_button_retry_after_failure_runs_immediately(
    hass, client, snapshot
):
    """An immediate retry reads the device again and publishes the new state."""
    entry = await setup(hass, client)
    client.read.side_effect = [ConnectionError("offline"), snapshot]
    refresh = {"entity_id": eid(hass, "button", "refresh")}

    with pytest.raises(HomeAssistantError) as first_error:
        await hass.services.async_call("button", "press", refresh, blocking=True)
    assert first_error.value.translation_key == "refresh_failed"

    await hass.services.async_call("button", "press", refresh, blocking=True)
    assert client.read.call_count == 2
    assert entry.runtime_data.last_update_success
    assert hass.states.get(eid(hass, "sensor", "battery_left")).state == "100"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert client.read.call_count == 2


async def test_refresh_button_after_success_reports_immediate_failure(
    hass, client, snapshot
):
    """A repeated press reports the result of its own refresh."""
    entry = await setup(hass, client)
    client.read.side_effect = [snapshot, ConnectionError("offline")]
    refresh = {"entity_id": eid(hass, "button", "refresh")}

    await hass.services.async_call("button", "press", refresh, blocking=True)
    assert entry.runtime_data.last_update_success

    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call("button", "press", refresh, blocking=True)
    assert error.value.translation_key == "refresh_failed"
    assert client.read.call_count == 2
    assert hass.states.get(eid(hass, "sensor", "battery_left")).state == "unavailable"


async def test_refresh_button_retries_after_cooldown_expires(hass, client, snapshot):
    entry = await setup(hass, client)
    client.read.side_effect = [snapshot, snapshot]
    refresh = {"entity_id": eid(hass, "button", "refresh")}

    await hass.services.async_call("button", "press", refresh, blocking=True)
    assert client.read.call_count == 1

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert client.read.call_count == 1

    await hass.services.async_call("button", "press", refresh, blocking=True)
    assert client.read.call_count == 2
    assert entry.runtime_data.last_update_success


async def test_refresh_after_write_unconfirmed_runs_immediately(hass, client, snapshot):
    """A refresh after an uncertain write reads state without repeating the write."""
    entry = await setup(hass, client)
    coordinator = entry.runtime_data
    refresh = {"entity_id": eid(hass, "button", "refresh")}
    await hass.services.async_call("button", "press", refresh, blocking=True)
    client.set_config.side_effect = WriteUnconfirmed("write acknowledgement lost")

    with pytest.raises(HomeAssistantError) as write_error:
        await coordinator.async_write("set_config", 0x2F, 0)
    assert write_error.value.translation_key == "write_unconfirmed"
    assert client.set_config.call_count == 1

    await hass.services.async_call("button", "press", refresh, blocking=True)
    assert client.read.call_count == 2
    assert client.set_config.call_count == 1
    assert coordinator.last_update_success
    assert hass.states.get(eid(hass, "sensor", "battery_left")).state == "100"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert client.read.call_count == 2


async def test_manual_refresh_does_not_poll_after_debouncer_cooldown(
    hass, client, snapshot
):
    entry = await setup(hass, client)
    refresh = {"entity_id": eid(hass, "button", "refresh")}

    await hass.services.async_call("button", "press", refresh, blocking=True)
    assert client.read.call_count == 1

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    assert client.read.call_count == 1
    assert entry.runtime_data.update_interval is None


async def test_all_tap_menus_and_new_actions_through_ha_services(hass, client):
    entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()
    expected = {
        "none",
        "play_pause",
        "volume_up",
        "volume_down",
        "previous_track",
        "next_track",
        "take_photo",
    }
    for gesture in ("single", "double", "triple"):
        for side in ("left", "right"):
            state = hass.states.get(eid(hass, "select", f"gesture_{gesture}_{side}"))
            assert set(state.attributes["options"]) == expected

    def write_gesture(gesture, side, action):
        return BudsClient(ADDRESS, socket_factory=FakeSocket).set_gesture(
            gesture, side, action
        )

    client.set_gesture.side_effect = write_gesture
    for key, option in (
        ("gesture_single_left", "previous_track"),
        ("gesture_double_right", "none"),
        ("gesture_triple_left", "take_photo"),
    ):
        entity_id = eid(hass, "select", key)
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity_id, "option": option},
            blocking=True,
        )
        assert hass.states.get(entity_id).state == option


async def test_writes_publish_full_readback_and_mismatch(hass, client, snapshot):
    entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()
    client.set_config.return_value = replace(snapshot, latency=False, equalizer=0)
    await hass.services.async_call(
        "switch",
        "turn_off",
        {"entity_id": eid(hass, "switch", "low_latency")},
        blocking=True,
    )
    client.set_config.assert_called_with(0x2F, 0)
    assert hass.states.get(eid(hass, "select", "equalizer")).state == "balanced"
    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": eid(hass, "select", "equalizer"), "option": "voice"},
            blocking=True,
        )
    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "equalizer_mismatch"


@pytest.mark.parametrize(
    ("failure", "translation_key", "battery_state", "latency_state"),
    [
        (DeviceRejected("Change rejected"), "command_rejected", "100", "on"),
        (ValueError("Unsupported change"), "change_not_supported", "100", "on"),
        (
            WriteUnconfirmed("Change could not be confirmed"),
            "write_unconfirmed",
            "unavailable",
            "unavailable",
        ),
        (
            ConnectionError("Connection lost"),
            "communication_failed",
            "unavailable",
            "unavailable",
        ),
        (
            RequestTimeout("Response timed out"),
            "communication_failed",
            "unavailable",
            "unavailable",
        ),
        (
            UnsupportedTransport("No RFCOMM"),
            "transport_unavailable",
            "unavailable",
            "unavailable",
        ),
        (
            IncompatibleDevice("Unknown model"),
            "compatibility_unconfirmed",
            "unavailable",
            "unavailable",
        ),
        (
            ProtocolError("Incomplete gesture"),
            "invalid_device_information",
            "unavailable",
            "unavailable",
        ),
        (
            BudsError("private technical details"),
            "communication_failed",
            "unavailable",
            "unavailable",
        ),
    ],
)
async def test_failed_write_preserves_readings_only_if_rejected(
    hass, client, failure, translation_key, battery_state, latency_state
):
    entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()
    last_read = eid(hass, "sensor", "last_read")
    timestamp = hass.states.get(last_read).state
    latency = eid(hass, "switch", "low_latency")
    client.set_config.side_effect = failure

    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": latency}, blocking=True
        )

    assert error.value.__cause__ is failure
    assert error.value.translation_key == translation_key
    assert error.value.translation_domain == DOMAIN
    assert error.value.generate_message
    if battery_state == "unavailable":
        last_error = entry.runtime_data.last_exception
        assert last_error.translation_domain == DOMAIN
        assert last_error.translation_key == translation_key
        assert last_error.generate_message
    client.set_config.assert_called_once()
    assert hass.states.get(eid(hass, "sensor", "battery_left")).state == battery_state
    assert hass.states.get(latency).state == latency_state
    assert hass.states.get(last_read).state == timestamp


async def test_stopped_coordinator_rejects_write_without_running_client(hass, client):
    entry = await setup(hass, client)
    coordinator = entry.runtime_data
    await coordinator.async_stop()

    with pytest.raises(HomeAssistantError) as error:
        await coordinator.async_write("set_config", 0x2F, 0)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "integration_stopped"
    client.set_config.assert_not_called()


async def test_read_only_options_do_not_write(hass, client):
    from custom_components.redmi_buds.select import EqualizerSelect, GestureSelect

    entry = await setup(hass, client)
    coordinator = entry.runtime_data
    equalizer = EqualizerSelect(coordinator)
    gesture = GestureSelect(coordinator, "long", "left", 0)

    with pytest.raises(HomeAssistantError) as eq_error:
        await equalizer.async_select_option("code_ff")
    with pytest.raises(HomeAssistantError) as gesture_error:
        await gesture.async_select_option("volume_up")

    assert eq_error.value.translation_domain == DOMAIN
    assert eq_error.value.translation_key == "equalizer_read_only"
    assert gesture_error.value.translation_domain == DOMAIN
    assert gesture_error.value.translation_key == "gesture_read_only"
    client.set_config.assert_not_called()
    client.set_gesture.assert_not_called()


@pytest.mark.parametrize(
    ("platform", "key", "service", "args", "translation_key", "client_method"),
    [
        ("switch", "low_latency", "turn_off", {}, "latency_mismatch", "set_config"),
        (
            "select",
            "gesture_long_left",
            "select_option",
            {"option": "none"},
            "gesture_mismatch",
            "set_gesture",
        ),
    ],
)
async def test_write_mismatch_publishes_readback_without_resending(
    hass, client, platform, key, service, args, translation_key, client_method
):
    entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()
    entity_id = eid(hass, platform, key)
    before = hass.states.get(entity_id).state

    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(
            platform, service, {"entity_id": entity_id, **args}, blocking=True
        )

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == translation_key
    getattr(client, client_method).assert_called_once()
    assert hass.states.get(entity_id).state == before


@pytest.mark.parametrize(
    ("language", "message"),
    [
        (
            "en",
            "The change may have been applied. Refresh the earbuds’ status before trying again.",
        ),
        (
            "fr",
            "La modification a peut-être été appliquée. Actualisez l’état des écouteurs avant de réessayer.",
        ),
    ],
)
async def test_action_error_translations_are_loaded(hass, client, language, message):
    await setup(hass, client)
    translations = await async_get_translations(
        hass, language, "exceptions", integrations={DOMAIN}
    )
    assert translations[f"component.{DOMAIN}.exceptions.write_unconfirmed.message"] == (
        message
    )


async def test_reported_read_only_long_press_actions(hass, client, snapshot):
    gestures = {**snapshot.gestures, 3: (4, 0xFF)}
    client.read.return_value = replace(snapshot, gestures=gestures)
    entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()

    for side, option in (("left", "volume_up"), ("right", "code_ff")):
        entity_id = eid(hass, "select", f"gesture_long_{side}")
        state = hass.states.get(entity_id)
        assert state.state == option
        assert state.attributes["options"] == [
            "none",
            "voice_assistant",
            "take_photo",
            option,
        ]
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(
                "select",
                "select_option",
                {"entity_id": entity_id, "option": option},
                blocking=True,
            )
        assert error.value.translation_domain == DOMAIN
        assert error.value.translation_key == "gesture_read_only"
        assert hass.states.get(entity_id).state == option

    client.set_gesture.assert_not_called()
    client.set_config.assert_not_called()

    for language, label in (("en", "Volume up"), ("fr", "Volume +")):
        translations = await async_get_translations(
            hass, language, "entity", integrations={DOMAIN}
        )
        for side in ("left", "right"):
            prefix = f"component.{DOMAIN}.entity.select.gesture_long_{side}.state"
            assert translations[f"{prefix}.volume_up"] == label
            assert f"{prefix}.code_ff" not in translations


async def test_long_press_controls_and_coupled_readback(hass, client, snapshot):
    gestures = {**snapshot.gestures, 4: (5, 4), 3: (0, 8)}
    client.read.return_value = replace(snapshot, gestures=gestures)
    entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()
    for side in ("left", "right"):
        state = hass.states.get(eid(hass, "select", f"gesture_long_{side}"))
        assert state.attributes["options"] == ["none", "voice_assistant", "take_photo"]

    def write_long(gesture, side, action):
        sock = FakeSocket()
        sock.config[2] = bytes.fromhex("04 05 04 01 02 03 02 05 04 03 00 08")
        return BudsClient(ADDRESS, socket_factory=lambda: sock).set_gesture(
            gesture, side, action
        )

    client.set_gesture.side_effect = write_long
    await hass.services.async_call(
        "select",
        "select_option",
        {
            "entity_id": eid(hass, "select", "gesture_long_right"),
            "option": "take_photo",
        },
        blocking=True,
    )
    client.set_gesture.assert_called_once_with(3, 1, 9)
    assert (
        hass.states.get(eid(hass, "select", "gesture_long_right")).state == "take_photo"
    )
    assert (
        hass.states.get(eid(hass, "select", "gesture_single_right")).state
        == "take_photo"
    )


@pytest.mark.parametrize("disabled", [False, True])
async def test_setup_removes_only_legacy_long_press_sensors(hass, client, disabled):
    registry = er.async_get(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        title="Redmi Buds 6 Play",
        data={"address": ADDRESS, "channel": 6},
    )
    entry.add_to_hass(hass)
    other_address = "AA:BB:CC:DD:EE:02"
    other_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=other_address,
        data={"address": other_address, "channel": 6},
        disabled_by=ConfigEntryDisabler.USER,
    )
    other_entry.add_to_hass(hass)

    removed = []
    preserved = []
    for side in ("left", "right"):
        key = f"gesture_long_{side}"
        legacy = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{ADDRESS}_{key}",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.USER if disabled else None,
        )
        renamed = registry.async_update_entity(
            legacy.entity_id, new_entity_id=f"sensor.custom_hold_{side}"
        )
        removed.append(renamed.entity_id)
        select = registry.async_get_or_create(
            "select", DOMAIN, f"{ADDRESS}_{key}", config_entry=entry
        )
        select = registry.async_update_entity(
            select.entity_id,
            new_entity_id=f"select.custom_hold_{side}",
            name=f"Custom hold {side}",
        )
        preserved.append(select)
        preserved.append(
            registry.async_get_or_create(
                "sensor", DOMAIN, f"{other_address}_{key}", config_entry=other_entry
            )
        )

    preserved.append(
        registry.async_get_or_create(
            "sensor", DOMAIN, f"{ADDRESS}_battery_left", config_entry=entry
        )
    )

    with patch("custom_components.redmi_buds.BudsClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client.read.assert_not_called()
    for entity_id in removed:
        assert registry.async_get(entity_id) is None
        assert hass.states.get(entity_id) is None
    for entity in preserved:
        assert registry.async_get(entity.entity_id).id == entity.id
    for side in ("left", "right"):
        key = f"gesture_long_{side}"
        assert eid(hass, "sensor", key) is None
        assert eid(hass, "select", key) == f"select.custom_hold_{side}"
        assert (
            registry.async_get(eid(hass, "select", key)).name == f"Custom hold {side}"
        )

    await entry.runtime_data.async_refresh()
    assert hass.states.get("select.custom_hold_left").state == "voice_assistant"
    assert hass.states.get("select.custom_hold_right").state == "take_photo"
    with patch("custom_components.redmi_buds.BudsClient", return_value=client):
        assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for entity_id in removed:
        assert registry.async_get(entity_id) is None
    for side in ("left", "right"):
        assert (
            eid(hass, "select", f"gesture_long_{side}") == f"select.custom_hold_{side}"
        )


async def test_io_does_not_block_event_loop_and_unload_interrupts(
    hass, client, snapshot
):
    started, release = threading.Event(), threading.Event()

    def blocking_read():
        started.set()
        if not release.wait(5):
            raise ConnectionError("test timed out")
        raise ConnectionError("stopped")

    # Use a regular function so the test harness runs it in the executor.
    client.read = blocking_read
    client.close = release.set
    entry = await setup(hass, client)
    task = asyncio.create_task(entry.runtime_data.async_refresh())
    # The event loop must remain responsive while the read is blocked.
    assert await hass.async_add_executor_job(started.wait, 2)
    assert not task.done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await task
    assert release.is_set()


async def test_diagnostics_redacts_identifiers_and_preserves_raw_batteries(
    hass, client
):
    from custom_components.redmi_buds.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()
    result = await async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(result)
    assert ADDRESS not in serialized
    assert "TEST-SERIAL" not in serialized
    assert result["device"]["battery_raw"] == [228, 228, 100]


async def test_flow_validation_and_duplicate(hass, client):
    with patch(
        "custom_components.redmi_buds.config_flow.BudsClient", return_value=client
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result["type"] == "form"
        with patch("custom_components.redmi_buds.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"address": "aa-bb-cc-dd-ee-01", "channel": 6}
            )
            await hass.async_block_till_done()
        assert result["type"] == "create_entry"
        assert result["data"] == {"address": ADDRESS, "channel": 6}
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_USER},
            data={"address": ADDRESS, "channel": 6},
        )
        assert result["reason"] == "already_configured"


@pytest.mark.parametrize(
    ("address", "probe_failure", "error"),
    [
        ("bad", None, "invalid_address"),
        (ADDRESS, IncompatibleDevice("unsupported"), "unsupported_device"),
        ("aa-bb-cc-dd-ee-01", ConnectionError("offline"), "cannot_connect"),
    ],
)
async def test_manual_setup_keeps_input_after_an_error(
    hass, client, address, probe_failure, error
):
    client.probe.side_effect = probe_failure
    flow = hass.config_entries.flow
    submitted = {"address": address, "channel": 7}
    with patch(
        "custom_components.redmi_buds.config_flow.BudsClient", return_value=client
    ):
        result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(result["flow_id"], submitted)
    assert error in result["errors"].values()
    fields = FlowManagerIndexView(flow)._prepare_result_json(result)["data_schema"]
    assert {
        field["name"]: field["description"]["suggested_value"] for field in fields
    } == submitted


async def test_manual_setup_rejects_a_boolean_channel_before_the_probe(hass):
    flow = hass.config_entries.flow
    with patch.object(BudsClient, "probe") as probe:
        result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await flow.async_configure(
            result["flow_id"], {"address": ADDRESS, "channel": True}
        )
    assert result["errors"] == {"base": "invalid_channel"}
    probe.assert_not_called()


async def test_invalid_saved_channel_reports_config_entry_error(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=ADDRESS,
        data={"address": ADDRESS, "channel": 31},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR


async def test_reconfigure_changes_only_channel_after_successful_probe(hass, client):
    entry = await setup(hass, client)
    coordinator = entry.runtime_data
    flow = hass.config_entries.flow
    view = FlowManagerIndexView(flow)
    probe = MagicMock(spec=BudsClient)
    probe.probe.side_effect = ConnectionError("offline")

    with patch(
        "custom_components.redmi_buds.config_flow.BudsClient", return_value=probe
    ) as probe_client:
        result = await flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        assert result["type"] == "form"
        fields = view._prepare_result_json(result)["data_schema"]
        assert [field["name"] for field in fields] == ["channel"]
        assert fields[0]["description"]["suggested_value"] == 6

        for invalid in (
            {"channel": 31},
            {"channel": 6.5},
            {"address": "AA:BB:CC:DD:EE:99", "channel": 7},
        ):
            with pytest.raises(InvalidData):
                await flow.async_configure(result["flow_id"], invalid)
        probe_client.assert_not_called()

        result = await flow.async_configure(result["flow_id"], {"channel": 7})
        assert result["errors"] == {"base": "cannot_connect"}
        fields = view._prepare_result_json(result)["data_schema"]
        assert fields[0]["description"]["suggested_value"] == 7
        probe_client.assert_called_once_with(ADDRESS, 7)
        assert entry.data == {"address": ADDRESS, "channel": 6}
        assert entry.runtime_data is coordinator

        probe.probe.side_effect = None
        with patch(
            "custom_components.redmi_buds.BudsClient", return_value=client
        ) as runtime_client:
            result = await flow.async_configure(result["flow_id"], {"channel": 7})
            await hass.async_block_till_done()
        runtime_client.assert_called_once_with(ADDRESS, 7)

    assert result["type"] == "abort"
    assert result["reason"] == "reconfigure_successful"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.unique_id == ADDRESS
    assert entry.data == {"address": ADDRESS, "channel": 7}
    assert entry.runtime_data is not coordinator


async def test_options_enable_periodic_refresh_and_reject_short_interval(hass, client):
    entry = await setup(hass, client)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == "form"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"poll_interval_minutes": 1}
    )
    assert result["type"] == "form"
    assert result["errors"] == {"poll_interval_minutes": "invalid_interval"}
    with patch("custom_components.redmi_buds.BudsClient", return_value=client):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"poll_interval_minutes": 5}
        )
        await hass.async_block_till_done()
    assert result["type"] == "create_entry"
    assert entry.options["poll_interval_minutes"] == 5
    client.read.assert_called_once()


async def test_refresh_options_serialize_to_a_visible_number_input(hass, client):
    entry = await setup(hass, client)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    # Check the form schema as serialized for the frontend.
    view = FlowManagerIndexView(hass.config_entries.options)
    fields = view._prepare_result_json(result)["data_schema"]
    field = next(item for item in fields if item["name"] == "poll_interval_minutes")
    assert field["default"] == 0
    number = field["selector"]["number"]
    assert number["mode"] == "box"
    assert number["min"] == 0
    assert number["max"] == 1440
    assert number["step"] == 1


async def test_firmware_sensor_and_device_metadata_clear_unknown_version(
    hass, client, snapshot
):
    with patch(
        "custom_components.redmi_buds.sensor.FirmwareSensor._attr_entity_registry_enabled_default",
        True,
    ):
        entry = await setup(hass, client)
    await entry.runtime_data.async_refresh()
    entity_id = eid(hass, "sensor", "firmware_raw")
    state = hass.states.get(entity_id)
    assert state.state == "2.0.2.2"
    assert state.attributes["firmware_raw"] == "20222022"
    registry = dr.async_get(hass)
    registered_sensor = er.async_get(hass).async_get(entity_id)
    device = registry.async_get(registered_sensor.device_id)
    assert device.model_id == "M2420E1"
    assert device.sw_version == "2.0.2.2"

    client.read.return_value = replace(
        snapshot, info=replace(snapshot.info, firmware_raw="20232023")
    )
    await entry.runtime_data.async_refresh()
    state = hass.states.get(entity_id)
    assert state.state == "20232023"
    assert state.attributes["version_source"] == "raw_unknown_signature"
    assert registry.async_get(device.id).sw_version is None


async def test_periodic_polling_refreshes_without_button(hass, client, freezer):
    await setup(hass, client, {"poll_interval_minutes": 5})
    client.read.assert_called_once()
    freezer.tick(timedelta(minutes=6))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert client.read.call_count == 2


@pytest.mark.parametrize(
    "name,likely", [("Redmi Buds 6 Play", True), ("My headphones", False)]
)
async def test_pick_paired_device_without_entering_mac(hass, client, name, likely):
    with (
        patch(
            "custom_components.redmi_buds.config_flow.async_list_paired_devices",
            AsyncMock(return_value=[PairedDevice(ADDRESS, name, likely)]),
        ),
        patch(
            "custom_components.redmi_buds.config_flow.BudsClient", return_value=client
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result["step_id"] == "user"
        # One candidate is preselected, no address or channel to type.
        assert result["data_schema"]({}) == {"device": ADDRESS, "manual_entry": False}
        client.probe.assert_not_called()
        with patch("custom_components.redmi_buds.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {}
            )
            await hass.async_block_till_done()
        assert result["type"] == "create_entry"
        assert result["data"] == {"address": ADDRESS, "channel": 6}
        client.probe.assert_called_once()


async def test_paired_name_is_not_accepted_without_product_validation(hass, client):
    client.probe.side_effect = IncompatibleDevice("unsupported product")
    with (
        patch(
            "custom_components.redmi_buds.config_flow.async_list_paired_devices",
            AsyncMock(return_value=[PairedDevice(ADDRESS, "Redmi Buds 6 Play", True)]),
        ),
        patch(
            "custom_components.redmi_buds.config_flow.BudsClient", return_value=client
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"device": ADDRESS}
        )
        assert result["errors"] == {"base": "unsupported_device"}
        assert result["type"] == "form"


@pytest.mark.parametrize("unavailable", [False, True])
async def test_paired_listing_empty_or_unavailable_falls_back_to_manual(
    hass, client, unavailable
):
    listing = (
        AsyncMock(side_effect=DiscoveryUnavailable("unavailable"))
        if unavailable
        else AsyncMock(return_value=[])
    )
    with (
        patch(
            "custom_components.redmi_buds.config_flow.async_list_paired_devices",
            listing,
        ),
        patch(
            "custom_components.redmi_buds.config_flow.BudsClient", return_value=client
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result["step_id"] == "manual"
        if unavailable:
            assert result["errors"] == {"base": "cannot_list_devices"}
        with patch("custom_components.redmi_buds.async_setup_entry", return_value=True):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"address": ADDRESS, "channel": 6}
            )
            await hass.async_block_till_done()
        assert result["type"] == "create_entry"


async def test_manual_fallback_can_be_chosen_from_device_list(hass):
    with patch(
        "custom_components.redmi_buds.config_flow.async_list_paired_devices",
        AsyncMock(return_value=[PairedDevice(ADDRESS, "Redmi Buds 6 Play", True)]),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"manual_entry": True}
        )
        assert result["step_id"] == "manual"


@pytest.mark.parametrize("fails", [False, True])
async def test_bluez_reader_uses_managed_objects_and_handles_failure(fails):
    from custom_components.redmi_buds.mma.bluez import async_list_paired_devices

    props = {"Paired": True, "Address": ADDRESS, "Name": "Redmi Buds 6 Play"}
    getter = (
        AsyncMock(side_effect=TimeoutError)
        if fails
        else AsyncMock(
            return_value={"/org/bluez/hci0/dev_1": {"org.bluez.Device1": props}}
        )
    )
    with patch("bluetooth_adapters.dbus.get_dbus_managed_objects", getter):
        if fails:
            with pytest.raises(DiscoveryUnavailable):
                await async_list_paired_devices()
        else:
            assert (await async_list_paired_devices())[0].address == ADDRESS
    getter.assert_awaited_once()


@pytest.mark.parametrize(
    "objects", [None, [], ["SENTINEL-RAW-ERROR AA:BB:CC:DD:EE:99"]]
)
async def test_bluez_malformed_managed_objects_are_unavailable(objects, caplog):
    from custom_components.redmi_buds.mma.bluez import async_list_paired_devices

    logger_name = "custom_components.redmi_buds.mma.bluez"
    getter = AsyncMock(return_value=objects)
    with (
        patch("bluetooth_adapters.dbus.get_dbus_managed_objects", getter),
        caplog.at_level(logging.DEBUG, logger=logger_name),
    ):
        with pytest.raises(DiscoveryUnavailable) as exc_info:
            await async_list_paired_devices()

    assert isinstance(exc_info.value.__cause__, TypeError)
    getter.assert_awaited_once()
    records = [r for r in caplog.records if r.name == logger_name]
    assert len(records) == 1
    assert records[0].getMessage() == "Paired-device discovery failed: TypeError"
    assert "SENTINEL-RAW-ERROR" not in caplog.text


async def test_bluez_empty_managed_objects_are_valid():
    from custom_components.redmi_buds.mma.bluez import async_list_paired_devices

    getter = AsyncMock(return_value={})
    with patch("bluetooth_adapters.dbus.get_dbus_managed_objects", getter):
        assert await async_list_paired_devices() == []
    getter.assert_awaited_once()


async def test_bluez_reader_propagates_cancellation():
    from custom_components.redmi_buds.mma.bluez import async_list_paired_devices

    getter = AsyncMock(side_effect=asyncio.CancelledError)
    with (
        patch("bluetooth_adapters.dbus.get_dbus_managed_objects", getter),
        pytest.raises(asyncio.CancelledError),
    ):
        await async_list_paired_devices()
    getter.assert_awaited_once()


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("SENTINEL-RAW-ERROR AA:BB:CC:DD:EE:99"),
        PermissionError("SENTINEL-RAW-ERROR AA:BB:CC:DD:EE:99"),
        IndexError("SENTINEL-RAW-ERROR AA:BB:CC:DD:EE:99"),
    ],
)
async def test_bluez_discovery_failure_logs_only_exception_type(error, caplog):
    from custom_components.redmi_buds.mma.bluez import async_list_paired_devices

    logger_name = "custom_components.redmi_buds.mma.bluez"
    with (
        patch(
            "bluetooth_adapters.dbus.get_dbus_managed_objects",
            AsyncMock(side_effect=error),
        ),
        caplog.at_level(logging.DEBUG, logger=logger_name),
    ):
        with pytest.raises(DiscoveryUnavailable) as exc_info:
            await async_list_paired_devices()
    assert exc_info.value.__cause__ is error
    records = [r for r in caplog.records if r.name == logger_name]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.DEBUG
    assert record.getMessage() == (
        f"Paired-device discovery failed: {type(error).__name__}"
    )
    assert record.exc_info is None
    assert record.stack_info is None


async def test_bluez_discovery_success_logs_nothing(caplog):
    from custom_components.redmi_buds.mma.bluez import async_list_paired_devices

    props = {"Paired": True, "Address": ADDRESS, "Name": "Redmi Buds 6 Play"}
    logger_name = "custom_components.redmi_buds.mma.bluez"
    with (
        patch(
            "bluetooth_adapters.dbus.get_dbus_managed_objects",
            AsyncMock(
                return_value={"/org/bluez/hci0/dev_1": {"org.bluez.Device1": props}}
            ),
        ),
        caplog.at_level(logging.DEBUG, logger=logger_name),
    ):
        assert (await async_list_paired_devices())[0].address == ADDRESS
    assert [r for r in caplog.records if r.name == logger_name] == []


async def test_switch_turn_on_writes_latency_one_and_publishes_on(
    hass, client, snapshot
):
    entry = await setup(hass, client)
    client.read.return_value = replace(snapshot, latency=False)
    await entry.runtime_data.async_refresh()
    switch = eid(hass, "switch", "low_latency")
    assert hass.states.get(switch).state == "off"
    client.set_config.return_value = replace(snapshot, latency=True)
    client.set_config.reset_mock()
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch}, blocking=True
    )
    client.set_config.assert_called_once_with(0x2F, 1)
    assert hass.states.get(switch).state == "on"
