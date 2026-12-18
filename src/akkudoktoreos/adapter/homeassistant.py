"""Home Assistant adapter."""

import os
from typing import Optional, Union

import pandas as pd
import requests
from loguru import logger
from pydantic import Field, PrivateAttr, computed_field, field_validator

from akkudoktoreos.adapter.adapterabc import AdapterProvider, instruction_payload
from akkudoktoreos.config.configabc import SettingsBaseModel
from akkudoktoreos.core.coreabc import documentation_mode, get_adapter
from akkudoktoreos.core.ems import EnergyManagementStage
from akkudoktoreos.utils.datetimeutil import DateTime, to_datetime

# Supervisor API endpoint and token (injected automatically in add-on container)
CORE_API = "http://supervisor/core/api"
TOKEN = os.environ.get("SUPERVISOR_TOKEN")

HEADERS = {
    "Authorization": f"Bearer {TOKEN}",
    "Content-Type": "application/json",
}

HOMEASSISTANT_ENTITY_ID_PREFIX = "sensor.eos_"

# Longest history imported for a key of device_measurement_history_keys [h].
HISTORY_IMPORT_MAX_HOURS = 48
HISTORY_IMPORT_HOLD_SECONDS = 120
"""Home Assistant stores a state only when it changes. The imported history repeats a value
at this step until the next change, so a constant temperature stays a fresh measurement."""


def homeassistant_api(
    base_url: Optional[str], token: Optional[str], purpose: str = "adapter.homeassistant"
) -> tuple[str, dict[str, str]]:
    """Base URL of the Home Assistant REST API and request headers.

    With ``base_url`` set, EOS talks to Home Assistant directly (standalone
    container): the URL is ``<base_url>/api`` and ``token`` must be a
    long-lived access token. Without it, the add-on Supervisor proxy is used with
    the injected ``SUPERVISOR_TOKEN``.

    Raises:
        RuntimeError: If no token is available.
    """
    if base_url:
        api = base_url.rstrip("/")
        if not api.endswith("/api"):
            api += "/api"
        if not token:
            raise RuntimeError(f"'{purpose}.token' is required when '{purpose}.base_url' is set.")
        bearer = token
    else:
        api = CORE_API
        bearer = token or os.environ.get("SUPERVISOR_TOKEN") or ""
        if not bearer:
            raise RuntimeError(
                "Missing SUPERVISOR_TOKEN environment variable. Outside the Home Assistant "
                f"add-on set '{purpose}.base_url' and '{purpose}.token'."
            )
    return api, {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}


def hold_entity_changes(
    changes: list[tuple[DateTime, Optional[float]]], end: DateTime, step_seconds: float
) -> list[tuple[DateTime, float]]:
    """Samples of a Home Assistant history with every value held until the next change.

    Home Assistant keeps a state until it changes and records only the change. Each
    numeric state is written at its change and then every ``step_seconds`` until the next
    change or ``end``. A non-numeric state (``None``, e.g. ``unavailable``) ends the hold.

    Args:
        changes: State changes, oldest first; ``None`` for a state that is not a number.
        end: End of the imported period.
        step_seconds: Repeat interval of a held value.

    Returns:
        Samples (time, value), oldest first.
    """
    if step_seconds <= 0:
        raise ValueError("step_seconds must be positive")
    samples: list[tuple[DateTime, float]] = []
    for index, (when, value) in enumerate(changes):
        if value is None:
            continue
        until = changes[index + 1][0] if index + 1 < len(changes) else end
        at = when
        while at < until:
            samples.append((at, value))
            at = at.add(seconds=step_seconds)
    return samples


class HomeAssistantAdapterCommonSettings(SettingsBaseModel):
    """Common settings for the home assistant adapter."""

    base_url: Optional[str] = Field(
        default=None,
        json_schema_extra={
            "description": (
                "Base URL of the Home Assistant instance for a direct connection, e.g. when "
                "EOS runs as a standalone container. Leave empty when EOS runs as a Home "
                "Assistant add-on (the Supervisor API is used)."
            ),
            "examples": [None, "http://homeassistant.local:8123"],
        },
    )
    token: Optional[str] = Field(
        default=None,
        json_schema_extra={
            "description": (
                "Long-lived access token for the direct connection. Prefer the environment "
                "variable EOS_ADAPTER__HOMEASSISTANT__TOKEN over storing it in the "
                "configuration file."
            ),
            "examples": [None],
        },
    )

    config_entity_ids: Optional[dict[str, str]] = Field(
        default=None,
        json_schema_extra={
            "description": (
                "Mapping of EOS config keys to Home Assistant entity IDs.\n"
                "The config key has to be given by a ‘/’-separated path\n"
                "e.g. devices/batteries/battery1/profile_adjustment/nominal_capacity_wh\n"
                "Devices are addressed by their device_id. The setting must exist."
            ),
            "examples": [
                {
                    "devices/batteries/battery1/profile_adjustment/nominal_capacity_wh": "sensor.battery1_capacity",
                }
            ],
        },
    )

    load_emr_entity_ids: Optional[list[str]] = Field(
        default=None,
        json_schema_extra={
            "description": "Entity ID(s) of load energy meter readings [kWh]",
            "examples": [
                ["sensor.load_energy_total_kwh"],
                ["sensor.load_emr1_kwh", "sensor.load_emr2_kwh"],
            ],
        },
    )

    grid_export_emr_entity_ids: Optional[list[str]] = Field(
        default=None,
        json_schema_extra={
            "description": "Entity ID(s) of export to grid energy meter readings [kWh]",
            "examples": [
                ["sensor.grid_export_energy_total_kwh"],
            ],
        },
    )

    grid_import_emr_entity_ids: Optional[list[str]] = Field(
        default=None,
        json_schema_extra={
            "description": "Entity ID(s) of import from grid energy meter readings [kWh]",
            "examples": [
                ["sensor.grid_import_energy_total_kwh"],
            ],
        },
    )

    pv_production_emr_entity_ids: Optional[list[str]] = Field(
        default=None,
        json_schema_extra={
            "description": "Entity ID(s) of PV production energy meter readings [kWh]",
            "examples": [
                ["sensor.pv_energy_total_kwh"],
                ["sensor.pv_emr1_kwh", "sensor.pv_emr2_kwh"],
            ],
        },
    )

    device_measurement_entity_ids: Optional[dict[str, str]] = Field(
        default=None,
        json_schema_extra={
            "description": (
                "Mapping of EOS device measurement keys to Home Assistant entity IDs. "
                "Registered keys such as 'battery1-soc-factor' are accepted; legacy "
                "underscore spellings are resolved when they uniquely match a registered key."
            ),
            "examples": [
                {
                    "ev11-soc-factor": "sensor.ev11_soc_factor",
                    "battery1-soc-factor": "sensor.battery1_soc_factor",
                }
            ],
        },
    )

    device_measurement_history_keys: Optional[list[str]] = Field(
        default=None,
        json_schema_extra={
            "description": (
                "Keys of 'device_measurement_entity_ids' whose Home Assistant history (every "
                "state change since the last import, at most "
                f"{HISTORY_IMPORT_MAX_HOURS} h) is imported instead of only the current "
                "state, e.g. the power of an appliance whose load profile is learned. A value "
                f"is repeated every {HISTORY_IMPORT_HOLD_SECONDS} s until it changes or the "
                "entity becomes unavailable."
            ),
            "examples": [["washer.power"]],
        },
    )

    device_instruction_entity_ids: Optional[list[str]] = Field(
        default=None,
        json_schema_extra={
            "description": (
                "Entity IDs for device (resource) instructions to be updated by EOS.\n"
                f"The device ids (resource ids) have to be prepended by '{HOMEASSISTANT_ENTITY_ID_PREFIX}' to build the entity_id.\n"
                f"E.g. The instruction for device id 'battery1' becomes the entity_id "
                f"'{HOMEASSISTANT_ENTITY_ID_PREFIX}battery1'."
            ),
            "examples": [
                [
                    f"{HOMEASSISTANT_ENTITY_ID_PREFIX}battery1",
                ]
            ],
        },
    )

    solution_entity_ids: Optional[list[str]] = Field(
        default=None,
        json_schema_extra={
            "description": (
                "Entity IDs for optimization solution keys to be updated by EOS.\n"
                f"The solution keys have to be prepended by '{HOMEASSISTANT_ENTITY_ID_PREFIX}' to build the entity_id.\n"
                f"E.g. solution key 'battery1_idle_op_mode' becomes the entity_id "
                f"'{HOMEASSISTANT_ENTITY_ID_PREFIX}battery1_idle_op_mode'."
            ),
            "examples": [
                [
                    f"{HOMEASSISTANT_ENTITY_ID_PREFIX}battery1_idle_mode_mode",
                ]
            ],
        },
    )

    # Computed fields
    @computed_field  # type: ignore[prop-decorator]
    @property
    def homeassistant_entity_ids(self) -> list[str]:
        """Entity IDs available at Home Assistant."""
        if documentation_mode():
            # Documentation shows no runtime state.
            return []
        try:
            adapter_eos = get_adapter()
            provider = adapter_eos.provider_by_id("HomeAssistant")
        except Exception:
            return []
        if not isinstance(provider, HomeAssistantAdapter):
            raise TypeError("HomeAssistant provider must be a HomeAssistantAdapter")
        try:
            result = provider.get_homeassistant_entity_ids()
        except Exception:
            return []
        return result

    @computed_field  # type: ignore[prop-decorator]
    @property
    def eos_solution_entity_ids(self) -> list[str]:
        """Entity IDs for optimization solution available at EOS."""
        if documentation_mode():
            # Documentation shows no runtime state.
            return []
        try:
            adapter_eos = get_adapter()
            provider = adapter_eos.provider_by_id("HomeAssistant")
        except Exception:
            return []
        if not isinstance(provider, HomeAssistantAdapter):
            raise TypeError("HomeAssistant provider must be a HomeAssistantAdapter")
        try:
            result = provider.get_eos_solution_entity_ids()
        except Exception:
            return []
        return result

    @computed_field  # type: ignore[prop-decorator]
    @property
    def eos_device_instruction_entity_ids(self) -> list[str]:
        """Entity IDs for energy management instructions available at EOS."""
        if documentation_mode():
            # Documentation shows no runtime state.
            return []
        try:
            adapter_eos = get_adapter()
            provider = adapter_eos.provider_by_id("HomeAssistant")
        except Exception:
            return []
        if not isinstance(provider, HomeAssistantAdapter):
            raise TypeError("HomeAssistant provider must be a HomeAssistantAdapter")
        try:
            result = provider.get_eos_device_instruction_entity_ids()
        except Exception:
            return []
        return result

    # Validators
    @field_validator("solution_entity_ids", mode="after")
    @classmethod
    def validate_solution_entity_ids(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        if value is None:
            return None
        for entity_id in value:
            if not entity_id.startswith(HOMEASSISTANT_ENTITY_ID_PREFIX):
                raise ValueError(
                    f"Invalid optimization solution entity id '{entity_id}': prefix '{HOMEASSISTANT_ENTITY_ID_PREFIX}' expected."
                )
        return value

    @field_validator("device_instruction_entity_ids", mode="after")
    @classmethod
    def validate_device_instruction_entity_ids(
        cls, value: Optional[list[str]]
    ) -> Optional[list[str]]:
        if value is None:
            return None
        for entity_id in value:
            if not entity_id.startswith(HOMEASSISTANT_ENTITY_ID_PREFIX):
                raise ValueError(
                    f"Invalid instruction entity id '{entity_id}': prefix '{HOMEASSISTANT_ENTITY_ID_PREFIX}' expected."
                )
        return value


class HomeAssistantAdapter(AdapterProvider):
    _legacy_device_measurement_key_warning_emitted: bool = PrivateAttr(default=False)
    _history_imported: dict[str, DateTime] = PrivateAttr(default_factory=dict)

    @classmethod
    def provider_id(cls) -> str:
        """Return the unique identifier for the adapter provider."""
        return "HomeAssistant"

    def _api(self) -> tuple[str, dict[str, str]]:
        settings = self.config.adapter.homeassistant
        return homeassistant_api(settings.base_url, settings.token)

    def get_homeassistant_entity_ids(self) -> list[str]:
        """Retrieve the available entity IDs from Home Assistant.

        Returns:
            list[str]: The available entity IDs, or [].

        Example:
            >>> entity_ids = get_homeassistant_entity_ids()
            >>> print(entity_ids)
            ["sensor.pv_all", "sensor.battery1_soc"]
        """
        api, headers = self._api()

        entity_ids = []

        url = f"{api}/states"
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.ok:
            data = resp.json()
            entity_ids = [
                entity["entity_id"]
                for entity in data
                if not entity["entity_id"].startswith(HOMEASSISTANT_ENTITY_ID_PREFIX)
            ]
            debug_msg = f"homeassistant_entity_ids: {entity_ids}"
            logger.debug(debug_msg)
        else:
            error_msg = f"Failed to read entity states: {resp.text}"
            logger.error(error_msg)
            raise ValueError(error_msg)

        return sorted(entity_ids)

    def _entity_id_from_solution_key(self, key: str) -> str:
        return HOMEASSISTANT_ENTITY_ID_PREFIX + key

    def get_eos_solution_entity_ids(self) -> list[str]:
        """Retrieve the available entity IDs for the EOS optimization solution.

        Returns:
            list[str]: The available entity IDs, or [].
        """
        solution_entity_ids = []
        try:
            optimization_solution_keys = self.config.optimization.keys
            for key in sorted(optimization_solution_keys):
                solution_entity_ids.append(self._entity_id_from_solution_key(key))
        except Exception:
            solution_entity_ids = []
        return solution_entity_ids

    @staticmethod
    def _resolve_device_measurement_key(measurement_key: str, registered_keys: set[str]) -> str:
        """Resolve a legacy underscore alias to one registered device measurement key."""
        if measurement_key in registered_keys:
            return measurement_key

        aliases = {key for key in registered_keys if key.replace("-", "_") == measurement_key}
        if len(aliases) == 1:
            return next(iter(aliases))
        if len(aliases) > 1:
            logger.warning(
                "Ambiguous legacy device measurement key '{}'; leaving it unchanged.",
                measurement_key,
            )
        return measurement_key

    def _entity_id_from_resource_id(self, resource_id: str) -> str:
        return HOMEASSISTANT_ENTITY_ID_PREFIX + resource_id

    def get_eos_device_instruction_entity_ids(self) -> list[str]:
        """Retrieve the available entity IDs for the EOS energy management plan instructions.

        Returns:
            list[str]: The available entity IDs, or [].
        """
        instruction_entity_ids = []
        plan = self.ems.plan()
        if plan:
            resource_ids = plan.get_resources()
            for resource_id in resource_ids:
                instruction_entity_ids.append(self._entity_id_from_resource_id(resource_id))
        return sorted(instruction_entity_ids)

    def set_entity_state(
        self, entity_id: str, state_value: str, attributes: dict | None = None
    ) -> None:
        """Post or update a Home Assistant entity state.

        Args:
            entity_id (str): The Home Assistant entity ID to update.
            state_value (str): The new state value for the entity.
            attributes (dict | None): Optional dictionary of additional attributes.

        Raises:
            requests.RequestException: If the HTTP request to Home Assistant fails.

        Example:
            >>> set_entity_state("sensor.energy_optimizer_status", "running")
        """
        api, headers = self._api()

        url = f"{api}/states/{entity_id}"
        data = {"state": state_value, "attributes": attributes or {}}
        resp = requests.post(url, headers=headers, json=data, timeout=10)
        if resp.status_code not in (200, 201):
            error_msg = f"Failed to update {entity_id}: {resp.text}"
            logger.error(error_msg)
            raise ValueError(error_msg)
        else:
            debug_msg = f"Updated {entity_id} = {state_value}"
            logger.debug(debug_msg)

    def get_entity_changes(
        self, entity_id: str, start: DateTime, end: DateTime
    ) -> list[tuple[DateTime, Optional[float]]]:
        """Return the state changes of an entity between start and end.

        A state that is not a number (``unavailable``, ``unknown``, ``on``) is ``None``.

        Raises:
            ValueError: If Home Assistant rejects the request.
        """
        api, headers = self._api()
        url = f"{api}/history/period/{start.isoformat()}"
        params = {
            "filter_entity_id": entity_id,
            "end_time": end.isoformat(),
            "minimal_response": "",
            "no_attributes": "",
            "significant_changes_only": "0",
        }
        resp = requests.get(url, headers=headers, params=params, timeout=30)
        if not resp.ok:
            raise ValueError(f"Failed to read the history of {entity_id}: {resp.text}")
        changes: list[tuple[DateTime, Optional[float]]] = []
        for series in resp.json():
            for item in series:
                value = self._convert_entity_state(str(item.get("state", "")))
                stamp = item.get("last_changed") or item.get("last_updated")
                if not stamp:
                    continue
                number = None if isinstance(value, bool) or not isinstance(value, float) else value
                changes.append((to_datetime(stamp), number))
        changes.sort(key=lambda change: change[0])
        return changes

    def get_entity_history(
        self, entity_id: str, start: DateTime, end: DateTime
    ) -> list[tuple[DateTime, float]]:
        """Return the numeric state changes of an entity between start and end.

        Raises:
            ValueError: If Home Assistant rejects the request.
        """
        return [
            (when, value)
            for when, value in self.get_entity_changes(entity_id, start, end)
            if value is not None
        ]

    async def _import_entity_history(self, measurement_key: str, entity_id: str) -> int:
        """Import the history since the last import into a measurement key.

        Every numeric state is repeated every ``HISTORY_IMPORT_HOLD_SECONDS`` until the next
        change (see ``hold_entity_changes``).
        """
        end = to_datetime()
        earliest = end.subtract(hours=HISTORY_IMPORT_MAX_HOURS)
        start = self._history_imported.get(measurement_key, earliest)
        if start < earliest:
            start = earliest
        samples = hold_entity_changes(
            self.get_entity_changes(entity_id, start, end), end, HISTORY_IMPORT_HOLD_SECONDS
        )
        for when, value in samples:
            await self.measurement.update_value(when, measurement_key, value)
        self._history_imported[measurement_key] = end
        logger.debug(f"Imported {len(samples)} samples of {entity_id} into {measurement_key}")
        return len(samples)

    def get_entity_state(self, entity_id: str) -> str:
        """Retrieve the current state of an entity from Home Assistant.

        Args:
            entity_id (str): The Home Assistant entity ID to query.

        Returns:
            str: The current state of the entity.

        Example:
            >>> state = get_entity_state("switch.living_room_lamp")
            >>> print(state)
            "on"
        """
        api, headers = self._api()

        url = f"{api}/states/{entity_id}"
        resp = requests.get(url, headers=headers, timeout=10)
        if resp.ok:
            data = resp.json()
            debug_msg = f"{entity_id}: {data['state']}"
            logger.debug(debug_msg)
            return data["state"]
        else:
            error_msg = f"Failed to read {entity_id}: {resp.text}"
            logger.error(error_msg)
            raise ValueError(error_msg)

    def _convert_entity_state(self, state: str) -> Union[bool, float, str, None]:
        """Convert a Home Assistant entity state to a Python value.

        This method converts the raw ``state`` string of a Home Assistant entity
        into an appropriate Python type, following Home Assistant's global
        state model and commonly used domain semantics.

        Conversion rules:

        **Availability states**
        - ``"unavailable"``, ``"unknown"``, ``"none"`` → ``None``

        **Binary / boolean states**
        Used by binary sensors and many device domains:
        - ``"on"``, ``"true"``, ``"yes"``, ``"open"``, ``"opening"``,
        ``"locked"``, ``"home"``, ``"detected"``, ``"active"`` → ``True``
        - ``"off"``, ``"false"``, ``"no"``, ``"closed"``, ``"closing"``,
        ``"unlocked"``, ``"not_home"``, ``"clear"``, ``"idle"`` → ``False``

        **Numeric states**
        - Values that can be parsed as numbers are converted to ``float``.
        This covers most sensor entities (temperature, power, energy, etc.).

        **Other states**
        - Any remaining states (e.g. ``"playing"``, ``"paused"``,
        ``"cooling"``, ``"heating"``, ``"standby"``, ``"jammed"``) are
        returned as their original string value.

        The input state is normalized using ``strip()`` and ``lower()`` before
        conversion. If numeric conversion fails, the original unmodified
        state string is returned.

        Args:
            state: Raw entity state as provided by Home Assistant.

        Returns:
            The converted entity state as one of:
            ``None``, ``bool``, ``float``, or ``str``.
        """
        raw_state = state
        value = state.strip().lower()

        # Availability / unknown states
        if value in {"unavailable", "unknown", "none"}:
            return None

        # States that semantically represent True
        if value in {
            "on",
            "true",
            "yes",
            "y",
            "open",
            "opening",
            "locked",
            "home",
            "detected",
            "active",
        }:
            return True

        # States that semantically represent False
        if value in {
            "off",
            "false",
            "no",
            "n",
            "closed",
            "closing",
            "unlocked",
            "not_home",
            "clear",
            "idle",
        }:
            return False

        # Numeric states (sensors, counters, percentages, etc.)
        try:
            return float(value)
        except ValueError:
            # Preserve original state for enums and free-text states
            return raw_state

    def _read_measurement_value(self, entity_id: str) -> Optional[float]:
        """Read the state of an entity as a numeric measurement value.

        The state is converted with :meth:`_convert_entity_state`. An entity that is
        ``unavailable``, ``unknown`` or ``none`` is a missing reading, not an error.

        Args:
            entity_id: The Home Assistant entity ID to read.

        Returns:
            The measurement value, or ``None`` when the entity has no state, or is
            unavailable or unknown.

        Raises:
            ValueError: If the state is not numeric, e.g. ``"playing"`` or ``"on"``.
        """
        state = self.get_entity_state(entity_id)
        if not state:
            return None
        value = self._convert_entity_state(state)
        if value is None:
            logger.debug(f"Entity {entity_id} is {state}: no measurement value this run")
            return None
        if isinstance(value, (bool, str)):
            raise ValueError(f"State '{state}' of entity '{entity_id}' is not a number.")
        return value

    async def _update_data(self) -> None:
        stage = self.ems.stage()
        if stage == EnergyManagementStage.DATA_ACQUISITION:
            # Device states (e.g. SoC) are read now: stamp them with the unrounded run
            # time, not the slot start, so freshness checks see their real age (#1447).
            # Meter readings stay on the slot start: energy is aggregated per slot.
            measured_at = self.ems.observation_datetime
            # Sync configuration
            entity_ids = self.config.adapter.homeassistant.config_entity_ids
            if entity_ids:
                for (
                    config_key,
                    entity_id,
                ) in entity_ids.items():
                    try:
                        state = self.get_entity_state(entity_id)
                        logger.debug(f"Entity {entity_id}: {state}")
                        value = self._convert_entity_state(state)
                        if value is None:
                            # Entity unavailable or unknown: keep the configured value.
                            # 0 and False are values and are applied.
                            continue
                        try:
                            # Only update an existing setting. Setting a path that names
                            # no setting, e.g. a device that is not configured, would
                            # silently add a new device.
                            self.config.get_nested_value(config_key)
                        except (AttributeError, IndexError, KeyError) as e:
                            raise ValueError(
                                f"Config key '{config_key}' of entity '{entity_id}' is not "
                                f"an existing setting: {e}"
                            ) from e
                        self.config.set_nested_value(config_key, value)
                    except Exception as e:
                        logger.error(f"{e}")

            # Retrieve measurements necessary for device simulations
            entity_ids = self.config.adapter.homeassistant.device_measurement_entity_ids
            if entity_ids:
                registered_measurement_keys = set(self.config.devices.measurement_keys)
                for (
                    measurement_key,
                    entity_id,
                ) in entity_ids.items():
                    configured_key = measurement_key
                    resolved_measurement_key = self._resolve_device_measurement_key(
                        measurement_key, registered_measurement_keys
                    )
                    if resolved_measurement_key != measurement_key:
                        if not self._legacy_device_measurement_key_warning_emitted:
                            logger.warning(
                                "Legacy device measurement key '{}' mapped to registered key '{}'.",
                                measurement_key,
                                resolved_measurement_key,
                            )
                            self._legacy_device_measurement_key_warning_emitted = True
                        measurement_key = resolved_measurement_key
                    history_keys = (
                        getattr(
                            self.config.adapter.homeassistant,
                            "device_measurement_history_keys",
                            None,
                        )
                        or []
                    )
                    if entity_id and (
                        configured_key in history_keys or measurement_key in history_keys
                    ):
                        # The state changes since the last import; the current state below
                        # then marks the observation time.
                        try:
                            await self._import_entity_history(measurement_key, entity_id)
                        except Exception as e:
                            logger.error(f"{e}")
                    if entity_id:
                        try:
                            measurement_value = self._read_measurement_value(entity_id)
                            if measurement_value is not None:
                                await self.measurement.update_value(
                                    measured_at, measurement_key, measurement_value
                                )
                        except Exception as e:
                            logger.error(f"{e}")

            # Retrieve measurements for load prediction
            entity_ids = self.config.adapter.homeassistant.load_emr_entity_ids
            if entity_ids:
                measurement_keys = self.config.measurement.load_emr_keys
                if measurement_keys is None:
                    measurement_keys = []
                for entity_id in entity_ids:
                    measurement_key = entity_id
                    if measurement_key not in measurement_keys:
                        measurement_keys.append(measurement_key)
                        self.config.measurement.load_emr_keys = measurement_keys
                    try:
                        measurement_value = self._read_measurement_value(entity_id)
                        if measurement_value is not None:
                            await self.measurement.update_value(
                                self.ems_start_datetime, measurement_key, measurement_value
                            )
                    except Exception as e:
                        logger.error(f"{e}")

            # Retrieve export to grid measurements
            entity_ids = self.config.adapter.homeassistant.grid_export_emr_entity_ids
            if entity_ids:
                measurement_keys = self.config.measurement.grid_export_emr_keys
                if measurement_keys is None:
                    measurement_keys = []
                for entity_id in entity_ids:
                    measurement_key = entity_id
                    if measurement_key not in measurement_keys:
                        measurement_keys.append(measurement_key)
                        self.config.measurement.grid_export_emr_keys = measurement_keys
                    try:
                        measurement_value = self._read_measurement_value(entity_id)
                        if measurement_value is not None:
                            await self.measurement.update_value(
                                self.ems_start_datetime, measurement_key, measurement_value
                            )
                    except Exception as e:
                        logger.error(f"{e}")

            # Retrieve import from grid measurements
            entity_ids = self.config.adapter.homeassistant.grid_import_emr_entity_ids
            if entity_ids:
                measurement_keys = self.config.measurement.grid_import_emr_keys
                if measurement_keys is None:
                    measurement_keys = []
                for entity_id in entity_ids:
                    measurement_key = entity_id
                    if measurement_key not in measurement_keys:
                        measurement_keys.append(measurement_key)
                        self.config.measurement.grid_import_emr_keys = measurement_keys
                    try:
                        measurement_value = self._read_measurement_value(entity_id)
                        if measurement_value is not None:
                            await self.measurement.update_value(
                                self.ems_start_datetime, measurement_key, measurement_value
                            )
                    except Exception as e:
                        logger.error(f"{e}")

            # Retrieve measurements for PV prediction
            entity_ids = self.config.adapter.homeassistant.pv_production_emr_entity_ids
            if entity_ids:
                measurement_keys = self.config.measurement.pv_production_emr_keys
                if measurement_keys is None:
                    measurement_keys = []
                for entity_id in entity_ids:
                    measurement_key = entity_id
                    if measurement_key not in measurement_keys:
                        measurement_keys.append(measurement_key)
                        self.config.measurement.pv_production_emr_keys = measurement_keys
                    try:
                        measurement_value = self._read_measurement_value(entity_id)
                        if measurement_value is not None:
                            await self.measurement.update_value(
                                self.ems_start_datetime, measurement_key, measurement_value
                            )
                    except Exception as e:
                        logger.error(f"{e}")

            # We got data - mark the update time
            self.update_datetime = to_datetime()

        if stage == EnergyManagementStage.CONTROL_DISPATCH:
            # Currently active optimization solution
            optimization_solution = self.ems.optimization_solution()
            entity_ids = self.config.adapter.homeassistant.solution_entity_ids
            if optimization_solution and entity_ids:
                df = optimization_solution.solution.to_dataframe()
                now = pd.Timestamp.now(tz=df.index.tz)
                rows = df.loc[:now]
                end = optimization_solution.valid_until
                if not rows.empty and (end is None or now.timestamp() < end.timestamp()):
                    row = rows.iloc[-1]
                    for entity_id in entity_ids:
                        solution_key = entity_id[len(HOMEASSISTANT_ENTITY_ID_PREFIX) :]
                        try:
                            self.set_entity_state(entity_id, row[solution_key])
                        except Exception as e:
                            logger.error(f"{e}")
            # Currently active instructions
            instructions = self.ems.plan().get_active_instructions()
            entity_ids = self.config.adapter.homeassistant.device_instruction_entity_ids
            if instructions and entity_ids:
                for instruction in instructions:
                    entity_id = self._entity_id_from_resource_id(instruction.resource_id)
                    payload = instruction_payload(instruction)
                    if entity_id in entity_ids and payload is not None:
                        # Home Assistant states are lower case by convention.
                        mode, attributes = payload
                        try:
                            self.set_entity_state(entity_id, mode.lower(), dict(attributes))
                        except Exception as e:
                            logger.error(f"{e}")
