import logging
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_DEVICE, CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ElnurGabarronAPI, ElnurGabarronAPIError
from .const import (
    CONF_ENERGY_SENSOR,
    CONF_EXTERNAL_METERS,
    CONF_POWER_SENSOR,
    CONF_SERIAL_ID,
    DEFAULT_SERIAL_ID,
    DOMAIN,
)
from .external_meter import METER_DESCRIPTIONS, meter_attributes_valid, resolve_source

_LOGGER = logging.getLogger(__name__)


class ElnurGabarronConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Elnur Gabarron."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        return ExternalMeterOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial step."""
        errors = {}

        if user_input is not None:
            # Prevent duplicates (stable, non-secret identifier)
            await self.async_set_unique_id(
                f"{user_input[CONF_USERNAME]}::{user_input.get(CONF_SERIAL_ID, DEFAULT_SERIAL_ID)}"
            )
            self._abort_if_unique_id_configured()

            # Validate the input
            try:
                await self._test_connection(user_input)
            except ElnurGabarronAPIError:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title="Elnur Gabarron Heaters",
                    data=user_input,
                )

        # Show form
        data_schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_SERIAL_ID, default=DEFAULT_SERIAL_ID): str,
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=data_schema,
            errors=errors,
        )

    async def _test_connection(self, user_input: dict[str, Any]) -> bool:
        """Test if we can authenticate with the API."""
        session = async_get_clientsession(self.hass)
        api = ElnurGabarronAPI(
            session=session,
            username=user_input[CONF_USERNAME],
            password=user_input[CONF_PASSWORD],
            serial_id=user_input.get(CONF_SERIAL_ID, DEFAULT_SERIAL_ID),
        )

        return await api.authenticate()


class ExternalMeterOptionsFlow(config_entries.OptionsFlow):
    """Link external meter sensors to one Elnur device at a time."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        devices = {
            identifier: device.name_by_user or device.name or identifier
            for device in dr.async_entries_for_config_entry(dr.async_get(self.hass), self.config_entry.entry_id)
            for domain, identifier in device.identifiers
            if domain == DOMAIN
        }
        if not devices:
            return self.async_abort(reason="no_devices")

        if user_input is not None and user_input[CONF_DEVICE] in devices:
            self._device = user_input[CONF_DEVICE]
            return await self.async_step_meter()

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_DEVICE): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(value=identifier, label=name)
                                for identifier, name in sorted(devices.items(), key=lambda item: item[1].casefold())
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_meter(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        registry = er.async_get(self.hass)
        meters = dict(self.config_entry.options.get(CONF_EXTERNAL_METERS, {}))
        current = meters.get(self._device, {})
        errors = {}

        if user_input is not None:
            link = {}
            if user_input.get(CONF_ENERGY_SENSOR) and not user_input.get(CONF_POWER_SENSOR):
                errors[CONF_POWER_SENSOR] = "power_required"
            for key, description in METER_DESCRIPTIONS.items():
                if not (source := user_input.get(key)):
                    continue
                registered = registry.async_get(source)
                entity_id = registered.entity_id if registered else source
                state = self.hass.states.get(entity_id)
                reference = registered.id if registered else entity_id
                if (
                    not entity_id.startswith("sensor.")
                    or (registered and registered.platform == DOMAIN)
                    or (reference != current.get(key) and not meter_attributes_valid(state, description))
                ):
                    errors[key] = "invalid_source"
                else:
                    link[key] = reference

            if not errors:
                if link:
                    meters[self._device] = link
                else:
                    meters.pop(self._device, None)
                options = dict(self.config_entry.options)
                if meters:
                    options[CONF_EXTERNAL_METERS] = meters
                else:
                    options.pop(CONF_EXTERNAL_METERS, None)
                return self.async_create_entry(title="", data=options)

        suggested = (
            user_input
            if user_input is not None
            else {
                key: entity_id
                for key, reference in current.items()
                if (entity_id := resolve_source(registry, reference)) is not None
            }
        )
        excluded = [
            item.entity_id for item in registry.entities.values() if item.platform == DOMAIN and item.domain == "sensor"
        ]
        schema = vol.Schema(
            {
                vol.Optional(key): selector.EntitySelector(
                    selector.EntitySelectorConfig(
                        domain="sensor", device_class=description.device_class, exclude_entities=excluded
                    )
                )
                for key, description in METER_DESCRIPTIONS.items()
            }
        )
        return self.async_show_form(
            step_id="meter", data_schema=self.add_suggested_values_to_schema(schema, suggested), errors=errors
        )
