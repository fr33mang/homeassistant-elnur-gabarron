"""Exercise external meter links through Home Assistant's options flow and registries."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import CONF_DEVICE, STATE_UNAVAILABLE
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.elnur_gabarron.const import CONF_ENERGY_SENSOR, CONF_EXTERNAL_METERS, CONF_POWER_SENSOR, DOMAIN
from custom_components.elnur_gabarron.socketio_coordinator import ElnurSocketIOCoordinator

from .fixtures import DEVICE_ID, ZONE_KEY, ZONE_OFF

SECOND_ZONE = f"{DEVICE_ID}_zone3"
POWER = {"device_class": "power", "unit_of_measurement": "kW", "state_class": "measurement"}
ENERGY = {"device_class": "energy", "unit_of_measurement": "Wh", "state_class": "total_increasing"}


@pytest.fixture
async def entry(hass, enable_custom_integrations):
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    coordinator = MagicMock(spec=ElnurSocketIOCoordinator)
    coordinator.data = {ZONE_KEY: ZONE_OFF, SECOND_ZONE: {**ZONE_OFF, "zone_id": 3, "name": "Other Heater"}}
    coordinator.group_name = "Test Home"
    coordinator.last_update_success = True
    with (
        patch("custom_components.elnur_gabarron.ElnurGabarronAPI.authenticate", return_value=True),
        patch("custom_components.elnur_gabarron.ElnurSocketIOCoordinator", return_value=coordinator),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry
        assert await hass.config_entries.async_unload(entry.entry_id)


async def open_meter_flow(hass, entry, zone=ZONE_KEY):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {CONF_DEVICE: zone})
    assert result["step_id"] == "meter"
    return result["flow_id"]


async def save(hass, flow_id, **sources):
    result = await hass.config_entries.options.async_configure(flow_id, sources)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


def metered_sensor(hass, kind, zone=ZONE_KEY):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_{zone}_external_{kind}")
    return hass.states.get(entity_id) if entity_id else None


async def test_link_power_per_device_and_restore_energy_after_reload(hass, entry, freezer):
    registry = er.async_get(hass)
    meter = registry.async_get_or_create("sensor", "test", "meter", suggested_object_id="meter_power")
    hass.states.async_set(meter.entity_id, "1", POWER)
    other_meter = "sensor.other_meter"
    hass.states.async_set(other_meter, "2", POWER)

    await save(hass, await open_meter_flow(hass, entry), power_sensor=meter.entity_id)
    assert entry.options[CONF_EXTERNAL_METERS] == {ZONE_KEY: {CONF_POWER_SENSOR: meter.id}}
    power = metered_sensor(hass, "power")
    energy = metered_sensor(hass, "energy")
    assert float(power.state) == 1000
    assert float(energy.state) == 0
    assert energy.attributes["state_class"] == "total_increasing"
    assert energy.attributes["unit_of_measurement"] == "kWh"
    heater = next(
        device
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (DOMAIN, ZONE_KEY) in device.identifiers
    )
    assert registry.async_get(power.entity_id).device_id == registry.async_get(energy.entity_id).device_id == heater.id
    assert metered_sensor(hass, "power", SECOND_ZONE) is None

    freezer.tick(timedelta(hours=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert float(metered_sensor(hass, "energy").state) == pytest.approx(1)

    # Adding another device reloads the entry without replacing the first link or its running total.
    await save(hass, await open_meter_flow(hass, entry, SECOND_ZONE), power_sensor=other_meter)
    assert float(metered_sensor(hass, "energy").state) == pytest.approx(1)
    assert float(metered_sensor(hass, "power", SECOND_ZONE).state) == 2000

    renamed = registry.async_update_entity(meter.entity_id, new_entity_id="sensor.renamed_meter")
    hass.states.async_remove(meter.entity_id)
    hass.states.async_set(renamed.entity_id, "0.5", POWER)
    await hass.async_block_till_done()
    assert float(metered_sensor(hass, "power").state) == 500

    hass.states.async_set(renamed.entity_id, STATE_UNAVAILABLE, POWER)
    await hass.async_block_till_done()
    assert metered_sensor(hass, "energy").state == STATE_UNAVAILABLE
    freezer.tick(timedelta(hours=2))
    hass.states.async_set(renamed.entity_id, "0", POWER)
    await hass.async_block_till_done()
    assert float(metered_sensor(hass, "energy").state) == pytest.approx(1)

    await save(hass, await open_meter_flow(hass, entry))
    assert entry.options[CONF_EXTERNAL_METERS] == {SECOND_ZONE: {CONF_POWER_SENSOR: other_meter}}
    hass.states.async_set(renamed.entity_id, "3", POWER)
    await hass.async_block_till_done()
    unlinked = metered_sensor(hass, "power")
    assert unlinked is None or unlinked.state == STATE_UNAVAILABLE


async def test_optional_energy_counter_and_source_validation(hass, entry, freezer):
    hass.states.async_set("sensor.power", "2", POWER)
    hass.states.async_set("sensor.energy", "35000", ENERGY)
    hass.states.async_set("sensor.invalid", "2", {**POWER, "unit_of_measurement": "Wh"})
    flow_id = await open_meter_flow(hass, entry)
    result = await hass.config_entries.options.async_configure(flow_id, {CONF_ENERGY_SENSOR: "sensor.energy"})
    assert result["errors"] == {CONF_POWER_SENSOR: "power_required"}
    result = await hass.config_entries.options.async_configure(flow_id, {CONF_POWER_SENSOR: "sensor.invalid"})
    assert result["errors"] == {CONF_POWER_SENSOR: "invalid_source"}
    await save(hass, flow_id, power_sensor="sensor.power", energy_sensor="sensor.energy")

    assert float(metered_sensor(hass, "energy").state) == 0
    freezer.tick(timedelta(hours=1))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert float(metered_sensor(hass, "energy").state) == 0  # the power integral is not used

    for reading, expected in [(35500, 0.5), (0, 0.5), (250, 0.75)]:
        hass.states.async_set("sensor.energy", str(reading), ENERGY)
        await hass.async_block_till_done()
        assert float(metered_sensor(hass, "energy").state) == pytest.approx(expected)

    await save(hass, await open_meter_flow(hass, entry), power_sensor="sensor.power")
    freezer.tick(timedelta(minutes=30))
    hass.states.async_set("sensor.power", "0", POWER)
    await hass.async_block_till_done()
    assert float(metered_sensor(hass, "energy").state) == pytest.approx(1.75)
