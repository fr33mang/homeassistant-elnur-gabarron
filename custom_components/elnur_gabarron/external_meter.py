"""Power and cumulative energy sensors for a linked Home Assistant meter."""

from datetime import datetime, timedelta
from math import isfinite

from homeassistant.components.sensor import (
    ATTR_STATE_CLASS,
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_UNIT_OF_MEASUREMENT, UnitOfEnergy, UnitOfPower
from homeassistant.core import Event, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter

from .const import CONF_ENERGY_SENSOR, CONF_POWER_SENSOR, DOMAIN

METER_DESCRIPTIONS = {
    CONF_POWER_SENSOR: SensorEntityDescription(
        key="external_power",
        name="Metered Power",
        device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    CONF_ENERGY_SENSOR: SensorEntityDescription(
        key="external_energy",
        name="Metered Energy",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=3,
    ),
}


def resolve_source(registry: er.EntityRegistry, reference: str) -> str | None:
    """Resolve a registry ID, or use the entity ID of an unregistered sensor."""
    if registered := registry.async_get(reference):
        return registered.entity_id
    return reference if reference.startswith("sensor.") else None


def meter_attributes_valid(state: State | None, description: SensorEntityDescription) -> bool:
    if state is None or state.attributes.get(ATTR_DEVICE_CLASS) != description.device_class:
        return False
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    if not isinstance(unit, str):
        return False
    if description.device_class == SensorDeviceClass.POWER:
        return unit in PowerConverter.VALID_UNITS
    return unit in EnergyConverter.VALID_UNITS and state.attributes.get(ATTR_STATE_CLASS) in (
        SensorStateClass.TOTAL,
        SensorStateClass.TOTAL_INCREASING,
    )


class ExternalMeterSensor(RestoreSensor):
    """Expose external power or track energy consumed since linking the meter."""

    _attr_has_entity_name = True
    _attr_available = False

    def __init__(self, device_info: DeviceInfo, reference: str, *, energy: bool, integrate_power: bool = False) -> None:
        self._attr_device_info = device_info
        self.entity_description = METER_DESCRIPTIONS[CONF_ENERGY_SENSOR if energy else CONF_POWER_SENSOR]
        _, identifier = next(iter(device_info["identifiers"]))
        self._attr_unique_id = f"{DOMAIN}_{identifier}_{self.entity_description.key}"
        self._reference = reference
        self._energy = energy
        self._integrate_power = integrate_power
        self._source_description = METER_DESCRIPTIONS[
            CONF_ENERGY_SENSOR if energy and not integrate_power else CONF_POWER_SENSOR
        ]
        self._source_id = None
        self._unsub_state = None
        self._previous: tuple[float, datetime] | None = None
        self._attr_native_value = 0.0 if energy else None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self._energy and (stored := await self.async_get_last_sensor_data()) is not None:
            if isinstance(stored.native_value, (int, float)) and isfinite(stored.native_value):
                self._attr_native_value = stored.native_value

        registry = er.async_get(self.hass)

        @callback
        def bind_source() -> bool:
            source_id = resolve_source(registry, self._reference)
            if source_id == self._source_id:
                return False
            unsubscribe_state()
            self._source_id = source_id
            self._previous = None
            self._update(self.hass.states.get(source_id) if source_id else None, dt_util.utcnow())
            if source_id:
                self._unsub_state = async_track_state_change_event(self.hass, source_id, self._source_changed)
            return True

        @callback
        def unsubscribe_state() -> None:
            if self._unsub_state:
                self._unsub_state()
                self._unsub_state = None

        @callback
        def registry_changed(event: Event) -> None:
            if bind_source():
                self.async_write_ha_state()

        bind_source()
        self.async_on_remove(unsubscribe_state)
        if not self._reference.startswith("sensor."):
            self.async_on_remove(self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, registry_changed))
        if self._integrate_power:
            self.async_on_remove(async_track_time_interval(self.hass, self._interval, timedelta(minutes=1)))

    @callback
    def _source_changed(self, event: Event) -> None:
        if event.data["entity_id"] == self._source_id:
            self._update(event.data["new_state"], event.time_fired)
            self.async_write_ha_state()

    @callback
    def _interval(self, now: datetime) -> None:
        self._update(self.hass.states.get(self._source_id) if self._source_id else None, now)
        self.async_write_ha_state()

    @callback
    def _update(self, state: State | None, now: datetime) -> None:
        value = None
        if state is not None and meter_attributes_valid(state, self._source_description):
            try:
                reading = float(state.state)
            except ValueError:
                pass
            else:
                if isfinite(reading) and reading >= 0:
                    converter = (
                        PowerConverter
                        if self._source_description.device_class == SensorDeviceClass.POWER
                        else EnergyConverter
                    )
                    value = converter.convert(
                        reading,
                        state.attributes[ATTR_UNIT_OF_MEASUREMENT],
                        self._source_description.native_unit_of_measurement,
                    )
        self._attr_available = value is not None
        if not self._energy:
            self._attr_native_value = value
            return

        if self._previous is not None:
            previous, since = self._previous
            if self._integrate_power:
                # The last power sample applies until the next change (or the start of an outage).
                self._attr_native_value += previous * max(0, (now - since).total_seconds()) / 3_600_000
            elif value is not None and value >= previous:
                # Don't count the meter's existing lifetime reading or a counter reset as new use.
                self._attr_native_value += value - previous
        self._previous = (value, now) if value is not None else None
