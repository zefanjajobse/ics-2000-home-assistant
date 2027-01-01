"""Regression tests for how light and switch commands reach the ICS-2000.

Only the two network calls of ics-2000-python are replaced, so the tests cover the
whole path from the Home Assistant action to the library's send functions. Time is
simulated: waiting in the command queue moves a fake clock instead of sleeping.

To run them with Python 3.13 and the Home Assistant version from poetry.lock:

    pip install -r tests/requirements.txt
    pytest
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ics_2000 import optimistic, queue
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from ics_2000.command import Command
from ics_2000.config import device_configs
from ics_2000.entities.dim_device import DimDevice
from ics_2000.entities.switch_device import SwitchDevice
from ics_2000.hub import Hub
from ics_2000.model.device_data import DeviceData

DOMAIN = "ics_2000"
LAMP_A, LAMP_B, SWITCH = 1, 2, 3
ON_OFF, DIM = 0, 1


class Clock:
    """A clock that only moves when the command queue waits, or when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@dataclass
class Transport:
    """Record every command offered to the network, and optionally fail or block."""

    clock: Clock
    sent: list[tuple[str, int, int, int]] = field(default_factory=list)
    sent_at: list[float] = field(default_factory=list)
    error: Exception | None = None
    started: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self) -> None:
        self.release.set()

    def record(self, route: str, command: Command) -> None:
        self.sent.append(
            (route, command.device_id, command.device_function, command.value)
        )
        self.sent_at.append(self.clock.now)
        self.started.set()
        assert self.release.wait(5)
        if self.error is not None:
            raise self.error


@pytest.fixture
def clock():
    """Replace the time used by the command queue and the optimistic state."""
    fake = Clock()
    with (
        patch.object(queue, "time", fake),
        patch.object(
            queue, "asyncio", SimpleNamespace(Lock=asyncio.Lock, sleep=fake.sleep)
        ),
        patch.object(optimistic, "time", fake),
    ):
        yield fake


@pytest.fixture
def transport(clock: Clock):
    """Replace the hub's cloud lookups and the two functions that send commands."""
    recorder = Transport(clock)

    def login(hub: Hub) -> dict[str, str]:
        hub.homes = [
            {
                "home_id": "1",
                "home_name": "Home",
                "mac": "001122334455",
                "aes_key": "00" * 16,
            }
        ]
        return {"1": "Home"}

    def get_devices_and_scenes(hub: Hub) -> list:
        def data(entity_id: int, device_type: int, name: str) -> DeviceData:
            module = {"id": entity_id, "name": name, "device": device_type}
            return DeviceData(
                "1", entity_id, name, device_type, False, {}, {"module": module}
            )

        hub.devices = [
            DimDevice(hub, data(LAMP_A, 2, "Lamp A"), device_configs[2]),
            DimDevice(hub, data(LAMP_B, 2, "Lamp B"), device_configs[2]),
            SwitchDevice(hub, data(SWITCH, 1, "Switch"), device_configs[1]),
        ]
        return hub.devices

    with (
        patch.object(Hub, "login", login),
        patch.object(Hub, "get_devices_and_scenes", get_devices_and_scenes),
        patch.object(Hub, "get_all_device_statuses", lambda hub: None),
        patch.object(
            Command,
            "send_to",
            lambda command, host, port, send_timeout=10000: recorder.record(
                "local", command
            ),
        ),
        patch.object(
            Command,
            "send_to_cloud",
            lambda command, email, password: recorder.record("cloud", command),
        ),
    ):
        yield recorder


def report(entry: MockConfigEntry, lamp_a: int = 0) -> None:
    """Let the hub report its status, with everything off except maybe lamp A."""
    coordinator = entry.runtime_data
    coordinator.hub.device_statuses = {
        LAMP_A: [lamp_a, 15],
        LAMP_B: [0, 15],
        SWITCH: [0],
    }
    coordinator.async_set_updated_data({})


async def setup_hub(
    hass: HomeAssistant, *, local: bool = True, interval: float = 0
) -> dict[int, str]:
    """Set up the integration and return the entity ids by ICS-2000 id."""
    data = {"username": "user", "password": "secret", "home_id": "1"}
    if local:
        data["ip_address"] = "192.0.2.1"
    entry = MockConfigEntry(
        domain=DOMAIN, data=data, options={"command_interval": interval}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # Start from a known state: everything reported as off, lamps at full brightness.
    report(entry)
    return {
        int(item.unique_id): item.entity_id
        for item in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
    }


async def call(hass: HomeAssistant, entity_id: str, action: str, **data) -> None:
    """Call turn_on or turn_off and wait until the command was handled."""
    await hass.services.async_call(
        entity_id.split(".")[0],
        action,
        {"entity_id": entity_id, **data},
        blocking=True,
    )


@pytest.fixture
def hass_config_dir() -> str:
    """Use the repository as config directory, so custom_components is found."""
    return str(Path(__file__).parent.parent)


@pytest.fixture(autouse=True)
def _custom_integrations(enable_custom_integrations: None) -> None:
    """Load the integration from custom_components."""


@pytest.fixture(autouse=True)
def _no_blueprints():
    """Keep script and automation from writing example blueprints to the repository."""
    with patch(
        "homeassistant.components.blueprint.models.DomainBlueprints.async_populate"
    ):
        yield


@pytest.mark.parametrize(("local", "route"), [(True, "local"), (False, "cloud")])
@pytest.mark.parametrize("device", [LAMP_A, SWITCH])
@pytest.mark.parametrize(("action", "value"), [("turn_on", 1), ("turn_off", 0)])
async def test_on_off_is_sent_exactly_once(
    hass: HomeAssistant, transport: Transport, local, route, device, action, value
) -> None:
    """An on/off action results in one command, over the configured route."""
    entities = await setup_hub(hass, local=local)

    await call(hass, entities[device], action)

    assert transport.sent == [(route, device, ON_OFF, value)]


@pytest.mark.parametrize(
    ("brightness", "level"), [(255, 15), (128, 8), (51, 3), (17, 1)]
)
async def test_dimming_is_scaled_and_sent_once(
    hass: HomeAssistant, transport: Transport, brightness, level
) -> None:
    """Dimming keeps using the cloud and the 0-15 scale of KAKU dimmers."""
    entities = await setup_hub(hass)
    await call(hass, entities[LAMP_A], "turn_on")
    transport.sent.clear()

    await call(hass, entities[LAMP_A], "turn_on", brightness=brightness)

    assert transport.sent == [("cloud", LAMP_A, DIM, level)]
    assert hass.states.get(entities[LAMP_A]).attributes["brightness"] == brightness


@pytest.mark.parametrize("interval", [0, 1, 4])
async def test_script_without_delays_uses_the_interval(
    hass: HomeAssistant, transport: Transport, interval
) -> None:
    """A script can switch several devices in a row; the queue spaces the commands."""
    entities = await setup_hub(hass, interval=interval)
    steps = [
        {"action": "light.turn_on", "target": {"entity_id": entities[LAMP_A]}},
        {"action": "light.turn_on", "target": {"entity_id": entities[LAMP_B]}},
        {"action": "switch.turn_on", "target": {"entity_id": entities[SWITCH]}},
        {
            "action": "light.turn_on",
            "target": {"entity_id": entities[LAMP_A]},
            "data": {"brightness": 128},
        },
    ]
    assert await async_setup_component(
        hass, "script", {"script": {"all_on": {"sequence": steps}}}
    )

    await hass.services.async_call("script", "all_on", blocking=True)

    assert transport.sent == [
        ("local", LAMP_A, ON_OFF, 1),
        ("local", LAMP_B, ON_OFF, 1),
        ("local", SWITCH, ON_OFF, 1),
        ("cloud", LAMP_A, DIM, 8),
    ]
    first = transport.sent_at[0]
    assert [at - first for at in transport.sent_at] == [
        0,
        interval,
        2 * interval,
        3 * interval,
    ]


@pytest.mark.parametrize("interval", [0, 1, 4])
async def test_simultaneous_sources_share_one_queue(
    hass: HomeAssistant, transport: Transport, interval
) -> None:
    """A script, a scene, an automation and a direct action do not overlap."""
    entities = await setup_hub(hass, interval=interval)
    turn_on_b = {"action": "light.turn_on", "target": {"entity_id": entities[LAMP_B]}}
    turn_on_switch = {
        "action": "switch.turn_on",
        "target": {"entity_id": entities[SWITCH]},
    }
    assert await async_setup_component(
        hass, "script", {"script": {"lamp_b": {"sequence": [turn_on_b]}}}
    )
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "triggers": {"trigger": "event", "event_type": "test_event"},
                "actions": [turn_on_switch],
            }
        },
    )
    assert await async_setup_component(hass, "scene", {})
    await call(hass, entities[LAMP_A], "turn_on")

    hass.bus.async_fire("test_event")
    await asyncio.gather(
        hass.services.async_call("script", "lamp_b", blocking=True),
        hass.services.async_call(
            "scene", "apply", {"entities": {entities[LAMP_A]: "off"}}, blocking=True
        ),
        call(hass, entities[SWITCH], "turn_off"),
    )
    await hass.async_block_till_done()

    assert sorted(transport.sent) == [
        ("local", LAMP_A, ON_OFF, 0),
        ("local", LAMP_A, ON_OFF, 1),
        ("local", LAMP_B, ON_OFF, 1),
        ("local", SWITCH, ON_OFF, 0),
        ("local", SWITCH, ON_OFF, 1),
    ]
    first = transport.sent_at[0]
    assert [at - first for at in transport.sent_at] == [
        number * interval for number in range(5)
    ]


@pytest.mark.parametrize("interval", [0, 1, 4])
async def test_quick_on_then_off_ends_off(
    hass: HomeAssistant, transport: Transport, interval
) -> None:
    """Turning off while the lamps are still being turned on ends with all off."""
    entities = await setup_hub(hass, interval=interval)

    await asyncio.gather(
        call(hass, entities[LAMP_A], "turn_on"),
        call(hass, entities[LAMP_B], "turn_on"),
        call(hass, entities[LAMP_A], "turn_off"),
        call(hass, entities[LAMP_B], "turn_off"),
    )

    assert transport.sent == [
        ("local", LAMP_A, ON_OFF, 1),
        ("local", LAMP_B, ON_OFF, 1),
        ("local", LAMP_A, ON_OFF, 0),
        ("local", LAMP_B, ON_OFF, 0),
    ]
    assert hass.states.get(entities[LAMP_A]).state == "off"
    assert hass.states.get(entities[LAMP_B]).state == "off"


@pytest.mark.parametrize("device", [LAMP_A, SWITCH])
async def test_failed_local_command_restores_the_state(
    hass: HomeAssistant, transport: Transport, device
) -> None:
    """A local timeout is reported once, and the entity does not keep a false state."""
    entities = await setup_hub(hass)
    transport.error = TimeoutError("Message timed out")

    with pytest.raises(TimeoutError):
        await call(hass, entities[device], "turn_on")

    assert transport.sent == [("local", device, ON_OFF, 1)]
    assert hass.states.get(entities[device]).state == "off"

    transport.error = None
    transport.sent.clear()
    await call(hass, entities[device], "turn_on")

    assert transport.sent == [("local", device, ON_OFF, 1)]
    assert hass.states.get(entities[device]).state == "on"


async def test_failed_dim_command_restores_the_brightness(
    hass: HomeAssistant, transport: Transport
) -> None:
    """A failed cloud command puts the previous brightness back."""
    entities = await setup_hub(hass)
    await call(hass, entities[LAMP_A], "turn_on")
    await call(hass, entities[LAMP_A], "turn_on", brightness=255)
    transport.error = ConnectionError("Cloud not reachable")

    with pytest.raises(ConnectionError):
        await call(hass, entities[LAMP_A], "turn_on", brightness=51)

    state = hass.states.get(entities[LAMP_A])
    assert state.state == "on"
    assert state.attributes["brightness"] == 255


@pytest.mark.parametrize("sending", [False, True])
async def test_cancelled_command_follows_the_hub_again(
    hass: HomeAssistant, transport: Transport, clock: Clock, sending
) -> None:
    """After a cancelled call the entity returns to the status of the hub.

    The call can be cancelled while its command waits in the queue (never sent) or
    while it is being sent (still delivered). The hub knows which of the two it was.
    """
    entities = await setup_hub(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    transport.release.clear()
    first = hass.async_create_task(
        call(hass, entities[LAMP_A if sending else LAMP_B], "turn_on")
    )
    assert await hass.async_add_executor_job(transport.started.wait, 5)
    task = first
    if not sending:
        task = hass.async_create_task(call(hass, entities[LAMP_A], "turn_on"))
        await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    transport.release.set()
    await hass.async_block_till_done()

    assert (("local", LAMP_A, ON_OFF, 1) in transport.sent) is sending
    clock.now += optimistic.CATCH_UP_SECONDS + 1
    report(entry, lamp_a=int(sending))
    assert hass.states.get(entities[LAMP_A]).state == ("on" if sending else "off")
    report(entry, lamp_a=0)
    assert hass.states.get(entities[LAMP_A]).state == "off"


async def test_cancelled_command_keeps_a_newer_request(
    hass: HomeAssistant, transport: Transport
) -> None:
    """Cancelling an older command does not touch the state of a newer one."""
    entities = await setup_hub(hass)
    await call(hass, entities[LAMP_A], "turn_on")
    transport.sent.clear()
    transport.started.clear()
    transport.release.clear()
    busy = hass.async_create_task(call(hass, entities[LAMP_B], "turn_on"))
    assert await hass.async_add_executor_job(transport.started.wait, 5)
    older = hass.async_create_task(call(hass, entities[LAMP_A], "turn_off"))
    await asyncio.sleep(0)
    newer = hass.async_create_task(call(hass, entities[LAMP_A], "turn_on"))
    await asyncio.sleep(0)

    older.cancel()
    with pytest.raises(asyncio.CancelledError):
        await older
    assert hass.states.get(entities[LAMP_A]).state == "on"
    transport.release.set()
    await asyncio.gather(busy, newer)

    assert transport.sent == [("local", LAMP_B, ON_OFF, 1), ("local", LAMP_A, ON_OFF, 1)]
    assert hass.states.get(entities[LAMP_A]).state == "on"


async def test_turning_on_a_lit_dimmer_does_not_send_on_again(
    hass: HomeAssistant, transport: Transport, clock: Clock
) -> None:
    """A second ON would start the dimming cycle, so the current level is sent.

    The hub does not see every remote control, so the light may really be off. That is
    why a command is still sent instead of skipping the action.
    """
    entities = await setup_hub(hass)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await call(hass, entities[LAMP_A], "turn_on")
    clock.now += optimistic.CATCH_UP_SECONDS + 1
    entry.runtime_data.hub.device_statuses[LAMP_A] = [1, 8]
    entry.runtime_data.async_set_updated_data({})
    transport.sent.clear()

    await call(hass, entities[LAMP_A], "turn_on")

    assert transport.sent == [("cloud", LAMP_A, DIM, 8)]
    assert hass.states.get(entities[LAMP_A]).state == "on"
    assert hass.states.get(entities[LAMP_A]).attributes["brightness"] == 136


async def test_quick_off_and_on_of_a_lit_dimmer_sends_on(
    hass: HomeAssistant, transport: Transport
) -> None:
    """While OFF still waits in the queue, the next ON is a normal ON."""
    entities = await setup_hub(hass, interval=4)
    await call(hass, entities[LAMP_A], "turn_on")

    await asyncio.gather(
        call(hass, entities[LAMP_B], "turn_on"),
        call(hass, entities[LAMP_A], "turn_off"),
        call(hass, entities[LAMP_A], "turn_on"),
    )

    assert transport.sent == [
        ("local", LAMP_A, ON_OFF, 1),
        ("local", LAMP_B, ON_OFF, 1),
        ("local", LAMP_A, ON_OFF, 0),
        ("local", LAMP_A, ON_OFF, 1),
    ]
    assert hass.states.get(entities[LAMP_A]).state == "on"


async def test_turn_on_after_a_cancelled_turn_on_still_reaches_the_light(
    hass: HomeAssistant, transport: Transport
) -> None:
    """A restarted script may cancel an ON that was never sent; the next one counts."""
    entities = await setup_hub(hass)
    transport.release.clear()
    busy = hass.async_create_task(call(hass, entities[LAMP_B], "turn_on"))
    assert await hass.async_add_executor_job(transport.started.wait, 5)
    waiting = hass.async_create_task(call(hass, entities[LAMP_A], "turn_on"))
    await asyncio.sleep(0)
    waiting.cancel()
    transport.release.set()
    await busy
    transport.sent.clear()

    await call(hass, entities[LAMP_A], "turn_on")

    assert transport.sent == [("cloud", LAMP_A, DIM, 15)]
