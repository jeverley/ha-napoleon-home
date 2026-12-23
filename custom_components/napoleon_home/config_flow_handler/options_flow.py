"""
Options flow for napoleon_home.

This module implements the options flow that allows users to modify integration
settings and manage grills after initial configuration.

Available actions:
    settings:     Adjust poll interval.
    fuel_type:    Choose a grill's fuel type when it can't be detected.
    add_grill:    Authenticate with Napoleon account and add another grill.
    remove_grill: Select and remove a configured grill.

For more information:
https://developers.home-assistant.io/docs/config_entries_options_flow_handler
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from custom_components.napoleon_home.api import (
    NapoleonHomeApiClient,
    NapoleonHomeApiClientAuthenticationError,
    NapoleonHomeApiClientCommunicationError,
    NapoleonHomeApiClientError,
)
from custom_components.napoleon_home.bluetooth import NapoleonHomeAlreadyBondedError, NapoleonHomeNotProvisionedError
from custom_components.napoleon_home.config_flow_handler.find_grill import async_find_grill, mac_variant_candidates
from custom_components.napoleon_home.config_flow_handler.schemas import get_options_schema
from custom_components.napoleon_home.const import (
    AYLA_REGIONS,
    CONF_ACCESS_TOKEN,
    CONF_BT_MAC,
    CONF_DEVICES,
    CONF_DSN,
    CONF_DTYPE,
    CONF_FUEL_TYPE,
    CONF_LOCAL_KEY,
    CONF_LOCAL_KEY_ID,
    CONF_MODEL,
    CONF_OEM_MODEL,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_EXPIRY,
    DOMAIN,
    LOGGER,
)
from custom_components.napoleon_home.device_profiles import (
    PRESTIGE_PROFILE,
    FuelType,
    get_profile_by_key,
    resolve_profile,
)
from homeassistant import config_entries
from homeassistant.components.bluetooth import async_rediscover_address
from homeassistant.const import CONF_PASSWORD, CONF_REGION, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

_PASSWORD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
        ),
    }
)

_FUEL_TYPE_AUTOMATIC = "automatic"


class NapoleonHomeOptionsFlow(config_entries.OptionsFlow):
    """
    Handle the options flow for napoleon_home.

    Presents a menu to adjust settings, choose a grill's fuel type, add a grill,
    or remove a grill. Add-grill authenticates with the stored account credentials (plus a
    re-entered password) and adds the selected device to ``entry.data[CONF_DEVICES]``.
    Remove-grill presents a picker and deletes the selected device.

    """

    def __init__(self) -> None:
        """Initialise options flow state."""
        self._devices: list[tuple[str, str, str, str]] = []  # [(dsn, name, mac, oem_model)]
        self._password: str = ""

    async def async_step_init(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Show the options menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["settings", "fuel_type", "add_grill", "remove_grill"],
        )

    async def async_step_settings(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Manage the poll interval setting."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="settings",
            data_schema=get_options_schema(self.config_entry.options),
        )

    async def async_step_fuel_type(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Choose the fuel type for each gas grill, or leave it to detection."""
        entry = self.config_entry
        devices: dict[str, dict[str, Any]] = entry.data.get(CONF_DEVICES, {})
        # Fields are labelled with the grill's name, so keep the names distinct.
        fields = {
            f"{device.get('name', dsn)} ({dsn})": dsn
            for dsn, device in devices.items()
            if get_profile_by_key(device.get(CONF_MODEL, PRESTIGE_PROFILE.key)).gas_models
        }
        if not fields:
            return self.async_abort(reason="no_gas_grills")

        if user_input is not None:
            updated_devices = dict(devices)
            for label, dsn in fields.items():
                device = {key: value for key, value in devices[dsn].items() if key != CONF_FUEL_TYPE}
                if user_input[label] != _FUEL_TYPE_AUTOMATIC:
                    device[CONF_FUEL_TYPE] = user_input[label]
                updated_devices[dsn] = device
            # The entry's update listener reloads it, which adds any tank entities.
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_DEVICES: updated_devices})
            return self.async_abort(reason="fuel_type_saved")

        selector = SelectSelector(
            SelectSelectorConfig(
                options=[_FUEL_TYPE_AUTOMATIC, *FuelType],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key="fuel_type",
            )
        )
        return self.async_show_form(
            step_id="fuel_type",
            data_schema=vol.Schema(
                {
                    vol.Required(label, default=devices[dsn].get(CONF_FUEL_TYPE, _FUEL_TYPE_AUTOMATIC)): selector
                    for label, dsn in fields.items()
                }
            ),
        )

    async def async_step_add_grill(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Authenticate and discover unconfigured grills to add."""
        errors: dict[str, str] = {}
        entry = self.config_entry
        username: str = entry.data[CONF_USERNAME]
        region_key: str = entry.data[CONF_REGION]

        if user_input is not None:
            password = user_input[CONF_PASSWORD]

            try:
                region = AYLA_REGIONS[region_key]
                session = async_get_clientsession(self.hass)
                client = NapoleonHomeApiClient(region, session)
                all_devices, _token, _refresh, _expiry = await client.async_list_devices(username, password)
            except NapoleonHomeApiClientAuthenticationError:
                errors["base"] = "invalid_auth"
            except NapoleonHomeApiClientCommunicationError:
                errors["base"] = "cannot_connect"
            except NapoleonHomeApiClientError:
                errors["base"] = "unknown"
            except Exception:  # noqa: BLE001
                LOGGER.exception("Unexpected exception during Napoleon Home add grill")
                errors["base"] = "unknown"
            else:
                configured_dsns = {
                    dsn
                    for domain_entry in self.hass.config_entries.async_entries(DOMAIN)
                    for dsn in domain_entry.data.get(CONF_DEVICES, {})
                }
                available: list[tuple[str, str, str, str]] = [
                    (dsn, name, mac, oem_model)
                    for dsn, name, mac, oem_model in all_devices
                    if dsn not in configured_dsns and mac
                ]

                if not available:
                    return self.async_abort(reason="no_devices_found")

                self._devices = available
                self._password = password

                if len(available) > 1:
                    return await self.async_step_pick_grill()
                result, errors = await self._async_try_create_device(client, available[0])
                if result is not None:
                    return result

        return self.async_show_form(
            step_id="add_grill",
            data_schema=_PASSWORD_SCHEMA,
            errors=errors,
            description_placeholders={"username": username},
        )

    async def async_step_pick_grill(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Let the user select which grill to add when multiple are available."""
        errors: dict[str, str] = {}

        if user_input is not None:
            selected_dsn = user_input[CONF_DSN]
            client = NapoleonHomeApiClient(
                AYLA_REGIONS[self.config_entry.data[CONF_REGION]], async_get_clientsession(self.hass)
            )
            device = next(device for device in self._devices if device[0] == selected_dsn)
            result, errors = await self._async_try_create_device(client, device)
            if result is not None:
                return result

        options = [SelectOptionDict(value=dsn, label=name) for dsn, name, _mac, _oem in self._devices]
        schema = vol.Schema(
            {
                vol.Required(CONF_DSN): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
                ),
            }
        )
        return self.async_show_form(
            step_id="pick_grill",
            data_schema=schema,
            errors=errors,
        )

    async def _async_try_create_device(
        self, client: NapoleonHomeApiClient, device: tuple[str, str, str, str]
    ) -> tuple[config_entries.ConfigFlowResult | None, dict[str, str]]:
        """Add a grill, returning the result or the error to show."""
        try:
            return await self._async_create_device(client, device), {}
        except NapoleonHomeApiClientAuthenticationError:
            error = "invalid_auth"
        except NapoleonHomeApiClientCommunicationError:
            error = "cannot_connect"
        except NapoleonHomeAlreadyBondedError:
            error = "already_bonded"
        except NapoleonHomeNotProvisionedError:
            error = "ble_not_provisioned"
        except ConfigEntryAuthFailed:
            error = "ble_key_rejected"
        except HomeAssistantError:
            error = "ble_auth_failed"
        except Exception:  # noqa: BLE001
            LOGGER.exception("Unexpected exception while adding a Napoleon Home grill")
            error = "unknown"
        return None, {"base": error}

    async def _async_create_device(
        self, client: NapoleonHomeApiClient, device: tuple[str, str, str, str]
    ) -> config_entries.ConfigFlowResult:
        """Fetch the local key, find the grill and add it to entry.data[CONF_DEVICES]."""
        dsn, name, cloud_mac, oem_model = device
        _, local_key, local_key_id, access_token, refresh_token, token_expiry = await client.async_get_local_key(
            self.config_entry.data[CONF_USERNAME], self._password, dsn=dsn
        )
        # The account can report the address of another interface, such as Wi-Fi, so
        # only an address that accepts the key is saved.
        mac = await async_find_grill(self.hass, cloud_mac, name, local_key, own=mac_variant_candidates(cloud_mac))

        profile = resolve_profile(oem_model)
        entry = self.config_entry
        updated_devices = {
            **entry.data.get(CONF_DEVICES, {}),
            dsn: {
                CONF_BT_MAC: mac,
                CONF_LOCAL_KEY: local_key,
                CONF_LOCAL_KEY_ID: local_key_id,
                CONF_MODEL: profile.key,
                CONF_OEM_MODEL: oem_model,
                CONF_DTYPE: await client.async_fetch_dtype(access_token, dsn) if profile.gas_models else None,
                "name": name,
            },
        }
        self.hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCESS_TOKEN: access_token,
                CONF_REFRESH_TOKEN: refresh_token,
                CONF_TOKEN_EXPIRY: token_expiry,
                CONF_DEVICES: updated_devices,
            },
        )
        await self.hass.config_entries.async_reload(entry.entry_id)
        return self.async_abort(reason="grill_added")

    async def async_step_remove_grill(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Select a configured grill to remove."""
        entry = self.config_entry
        devices = entry.data.get(CONF_DEVICES, {})

        if not devices:
            return self.async_abort(reason="no_devices_found")

        if user_input is not None:
            dsn_to_remove = user_input["mac"]
            self.hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_DEVICES: {dsn: d for dsn, d in devices.items() if dsn != dsn_to_remove}},
            )
            await self.hass.config_entries.async_reload(entry.entry_id)
            registry = dr.async_get(self.hass)
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
                if (DOMAIN, dsn_to_remove) in device.identifiers:
                    registry.async_remove_device(device.id)
            # Offer the grill again if it is still nearby, as deleting the device does.
            async_rediscover_address(self.hass, devices[dsn_to_remove][CONF_BT_MAC])
            return self.async_abort(reason="grill_removed")

        options = [SelectOptionDict(value=mac, label=d.get("name", mac)) for mac, d in devices.items()]
        schema = vol.Schema(
            {
                vol.Required("mac"): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST)
                ),
            }
        )
        return self.async_show_form(
            step_id="remove_grill",
            data_schema=schema,
        )


__all__ = ["NapoleonHomeOptionsFlow"]
