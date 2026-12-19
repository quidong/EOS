"""The thermal devices of a planning request: one per heat source with a thermal zone.

Each enabled heat pump source whose zone is enabled becomes one thermal device
(``thermal.planninginput.build_thermal_device``). What it needs and where it comes from:

- building model and distribution: ``thermal.zones.<zone>.model_parameters`` and
  ``.distribution`` (learned parameters are not stored in the configuration);
- heat pump with performance map: ``devices.heat_sources.<source>.heat_pump``;
- initial temperatures: the causal state estimate of ``thermal.thermallearning`` from the
  measured room, outdoor and heat source power history, projected to the run time;
- outdoor temperature per slot: the weather forecast (``weather_temp_air``);
- delivery temperature per slot: the heating curve or the fixed rating temperature;
- occupied comfort shortfall: ``thermal.zones.<zone>.comfort`` weighted by the presence forecast
  per slot where a presence area is bound; the protection minimum applies independently;
- operating state before slot 0: the measured heat source power.

Whatever is missing is an error that names it; nothing is assumed.
"""

import math
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import numpy as np
from loguru import logger

from akkudoktoreos.core.coreabc import ConfigMixin, MeasurementMixin, PredictionMixin
from akkudoktoreos.devices.heatpump import (
    HeatPumpElectricalSettings,
    HeatPumpProfile,
    evaluate_water_heating_curve,
    infer_thermal_power_from_electric,
)
from akkudoktoreos.devices.models.thermal import ThermalParams
from akkudoktoreos.devices.settings.heatsourcesettings import (
    HeatPumpConfiguration,
    HeatSourceSettings,
)
from akkudoktoreos.measurement.quality import MeasurementSample
from akkudoktoreos.optimization.request.grid import TimeGrid, read_series
from akkudoktoreos.optimization.solutionmodel import PlanningWarning
from akkudoktoreos.prediction.presence import PresenceCommonSettings, PresenceEstimate
from akkudoktoreos.prediction.weatherabc import WeatherDataRecord
from akkudoktoreos.thermal.planninginput import build_thermal_device
from akkudoktoreos.thermal.thermalcalibration import (
    STORE_NAME,
    ThermalCalibrationStore,
    fit_zone_model,
    record_attempt,
)
from akkudoktoreos.thermal.thermalcomfort import (
    DEFAULT_ABSENCE_MINIMUM_C,
    reported_absence_band,
)
from akkudoktoreos.thermal.thermaldistribution import (
    AirDistributionSettings,
    DirectDistributionSettings,
    WaterDistributionSettings,
)
from akkudoktoreos.thermal.thermaldistributionlearning import (
    estimate_emitter_temperature,
)
from akkudoktoreos.thermal.thermallearning import (
    estimate_thermal_state,
    latest_measurement,
    measured_samples,
    sample_values,
)
from akkudoktoreos.thermal.thermalmodels import (
    ThermalBuildingRC2Parameters,
    ThermalComfortBand,
)
from akkudoktoreos.thermal.thermalsettings import ThermalZoneSettings
from akkudoktoreos.utils.datetimeutil import (
    compare_datetimes,
    to_datetime,
    to_duration,
    to_wall_datetime,
)

# Rated power above which a heat source counts as running: its standby power plus the larger of
# half its configured minimum electric power and this floor [W].
RUNNING_THRESHOLD_FLOOR_W = 50.0

# Highest room target of the user that moves the comfort band [degC].
MAX_ROOM_TARGET_C = 24.0

# Code of the warning for a heat source that is left out of the planning.
THERMAL_NOT_PLANNED = "thermal_not_planned"

# Code of the warning for a heat plan that the solver could not compute.
THERMAL_HEAT_PLAN_FAILED = "thermal_heat_plan_failed"

# Code of the warning for a room that falls below its protection minimum in the plan.
THERMAL_PROTECTION_VIOLATED = "thermal_protection_violated"

# Failures of the process, not of the input: never turned into a warning about the heat source.
SYSTEM_ERRORS = (MemoryError, RecursionError, SystemError)


@dataclass(frozen=True, eq=False)
class ThermalDeviceInfo:
    """A thermal device of the problem with what the solution needs to describe its plan.

    Attributes:
        source_id: Device id of the heat source.
        zone_id: Id of the thermal zone it heats.
        params: The device of the planning problem.
        bands: Comfort band per slot (minimum, target, maximum room temperature).
        comfort_eur_per_kh: Price of a Kelvin hour outside the comfort band.
        protection_eur_per_kh: Additional price of a Kelvin hour below the protection minimum.
        presence_probability: Forecast probability per slot, possibly missing.
        presence_comfort_weight: Presence probability used to price comfort, including safety overrides.
    """

    source_id: str
    zone_id: str
    params: ThermalParams
    bands: tuple[ThermalComfortBand, ...]
    comfort_eur_per_kh: float
    protection_eur_per_kh: float
    presence_probability: Optional[tuple[Optional[float], ...]] = None
    presence_comfort_weight: Optional[np.ndarray] = None


def electric_heater_configuration(
    source: HeatSourceSettings, zone: ThermalZoneSettings
) -> HeatPumpConfiguration:
    """Return the performance map of an electric heater: heat equals electricity.

    The map covers every outdoor and delivery temperature, from 0 (or the minimum electric
    power) up to ``max_electric_power_w``. It heats water with a water distribution and air
    otherwise.
    """
    water = zone.distribution is not None and zone.distribution.kind == "water"
    corners = [(outdoor, delivery) for outdoor in (-50.0, 60.0) for delivery in (0.0, 100.0)]

    def capacity(power_w: float) -> list[dict[str, float]]:
        return [
            {
                "outdoor_temperature_c": outdoor,
                "delivery_temperature_c": delivery,
                "thermal_power_w": power_w,
            }
            for outdoor, delivery in corners
        ]

    profile = HeatPumpProfile.model_validate(
        {
            "profile_id": f"electric_{source.device_id}",
            "heat_pump_type": "air_to_water" if water else "air_to_air",
            "cop_points": [
                {"outdoor_temperature_c": o, "delivery_temperature_c": d, "cop": 1.0}
                for o, d in corners
            ],
            "thermal_max_points": capacity(source.max_electric_power_w),
            "thermal_min_points": (
                capacity(source.min_electric_power_w) if source.min_electric_power_w > 0 else []
            ),
            "cop_includes_defrost": True,
            "provenance": {
                "source": "electric_heater",
                "quality": "user_supplied",
                "electric_power_basis": "total_system",
            },
        }
    )
    return HeatPumpConfiguration(
        custom_profile=profile,
        delivery_temperature_c=50.0,
        electrical=HeatPumpElectricalSettings(
            standby_power_w=0.0, running_auxiliary_power_w=0.0, extras_are_outside_cop=True
        ),
    )


def max_heat_w(profile: HeatPumpProfile) -> float:
    """Return the size of a heat pump: its largest heat in the performance map [W].

    The delivered heat of a defrost cannot take more heat from the room than this.
    """
    return max(
        [point.thermal_power_w for point in profile.thermal_max_points]
        + [point.thermal_power_w for point in profile.operating_points]
    )


def _latest(
    samples: list[MeasurementSample], now: datetime, age: int, what: str
) -> MeasurementSample:
    """Return the newest sample, which must be a fresh measured value; the error names the input."""
    try:
        return latest_measurement(samples, now, age)
    except ValueError as exc:
        raise ValueError(f"The measurement of {what} is unusable: {exc}.") from exc


def _quarter_start(moment: datetime) -> datetime:
    """Return the start of the quarter hour containing a moment."""
    return to_datetime(math.floor(moment.timestamp() / 900) * 900, in_timezone="UTC")


def at_shared_comfort_price(devices: list[ThermalDeviceInfo]) -> list[ThermalDeviceInfo]:
    """Return the devices with the first two shortfall tiers relative to the shared price.

    The objective multiplies the tier weights of all heat sources by the highest comfort price.
    The prices of the first two tiers belong to their source and must not rise with it. The third
    tier is the comfort price itself.
    """
    shared = max((info.comfort_eur_per_kh for info in devices), default=0.0)
    result = []
    for info in devices:
        weight = info.params.under_weight
        presence = info.presence_comfort_weight is not None  # only then there are tiers
        if presence and weight is not None and info.comfort_eur_per_kh < shared:
            scale = np.array([info.comfort_eur_per_kh / shared] * 2 + [1.0])
            info = replace(info, params=replace(info.params, under_weight=weight * scale))
        result.append(info)
    return result


_START_LOSS_HINTED: set[str] = set()


def hint_missing_start_loss(device_id: str, heat_pump: HeatPumpConfiguration) -> bool:
    """Log once per heat pump that its starts cost nothing in the plan.

    Without ``electrical.startup_energy_wh`` or ``electrical.startup_warmup_seconds`` a start
    is free for the optimizer, which may then switch the heat pump on and off from slot to
    slot (short cycling).

    Args:
        device_id: Device id of the heat source.
        heat_pump: Heat pump configuration of the heat source.

    Returns:
        True if the hint was logged now, False if the heat pump prices its starts or was
        already named.
    """
    electrical = heat_pump.electrical
    if (electrical is not None and electrical.startup_modelled) or device_id in _START_LOSS_HINTED:
        return False
    _START_LOSS_HINTED.add(device_id)
    logger.info(
        f"Heat pump {device_id}: starts cost nothing in the plan, which may switch it on and "
        "off from slot to slot. Set heat_pump.electrical.startup_warmup_seconds (or "
        "startup_energy_wh) to price a start."
    )
    return True


class ThermalResolver(ConfigMixin, MeasurementMixin, PredictionMixin):
    """Resolve the thermal devices of one planning from configuration, measurements, forecasts."""

    def __init__(
        self,
        grid: TimeGrid,
        blocks: Optional[dict[str, list[Any]]] = None,
        absences: Optional[list[Any]] = None,
    ) -> None:
        """Prepare the resolver.

        Args:
            grid: Time grid of the planning.
            blocks: Per heat source id the periods (objects with ``start`` and ``end``) in
                which it must not run. Times without timezone are local time of the configured
                location.
            absences: Reported absences of this run, for the presence forecast.
        """
        self.grid = grid
        zone = self.config.general.timezone or "UTC"
        self.blocks = {
            source_id: [
                (to_wall_datetime(p.start, zone), to_wall_datetime(p.end, zone)) for p in periods
            ]
            for source_id, periods in (blocks or {}).items()
        }
        for source_id, intervals in self.blocks.items():
            for start, end in intervals:
                if compare_datetimes(end, start).le:
                    raise ValueError(
                        f"A block of heat source {source_id} must end after its start: "
                        f"{start} to {end}."
                    )
        self.absences = absences or []
        self._forecast: dict[str, tuple[list[PresenceEstimate], int]] = {}
        unknown = set(self.blocks) - {
            s.device_id for s in self.config.devices.heat_sources.values() if s.enabled
        }
        if unknown:
            raise ValueError(
                f"Blocks supplied for unknown or disabled heat sources: {sorted(unknown)}."
            )

    def _blocked(self, source_id: str) -> Optional[np.ndarray]:
        """Return the blocked mask per slot of a heat source, None without blocks."""
        periods = self.blocks.get(source_id)
        if not periods:
            return None
        grid = self.grid
        mask = np.zeros(grid.control_slots, dtype=bool)
        for slot in range(grid.control_slots):
            begin = grid.slot_start(slot).timestamp()
            end = begin + grid.interval_seconds
            mask[slot] = any(
                first.timestamp() < end and last.timestamp() > begin for first, last in periods
            )
        return mask

    async def resolve(self) -> list[ThermalDeviceInfo]:
        """Return one thermal device per enabled heat source (none without any).

        Raises:
            ValueError: For an incomplete or unsupported configuration, a missing measurement
                or forecast, or a state that cannot be estimated; the message names the input.
        """
        sources = [s for s in (self.config.devices.heat_sources or {}).values() if s.enabled]
        if not sources:
            return []
        result = []
        for source in sources:
            result.append(await self._device(source))
        return at_shared_comfort_price(result)

    async def resolve_available(self) -> tuple[list[ThermalDeviceInfo], list[PlanningWarning]]:
        """Return the thermal devices that can be set up and a warning for each that cannot.

        A heat source whose device cannot be built (stale or missing measurement, no outdoor
        forecast, incomplete configuration) is left out with a ``thermal_not_planned`` warning
        that names the cause, so the electrical planning (batteries, vehicles, appliances) is
        not lost with it. Nothing is hidden: the cause is logged and goes into the solution.
        A failure of the process itself (``MemoryError``, ``RecursionError``, ``SystemError``)
        says nothing about the heat source and is raised, not reported as a missing input.

        Raises:
            MemoryError: When the process runs out of memory.
            RecursionError: When the interpreter stack is exhausted.
            SystemError: For an internal error of the interpreter.
        """
        sources = [s for s in (self.config.devices.heat_sources or {}).values() if s.enabled]
        devices: list[ThermalDeviceInfo] = []
        warnings: list[PlanningWarning] = []
        for source in sources:
            try:
                device = await self._device(source)
                devices.append(device)
            except SYSTEM_ERRORS:
                raise
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                logger.warning(
                    "Heat source {} is not planned, the other devices are: {}",
                    source.device_id,
                    message,
                )
                warnings.append(
                    PlanningWarning(
                        code=THERMAL_NOT_PLANNED,
                        message=message,
                        devices=[source.device_id],
                    )
                )
        return at_shared_comfort_price(devices), warnings

    def _heat_pump(self, source: HeatSourceSettings) -> HeatPumpConfiguration:
        """Return the heat pump of a source; an electric heater as a map with COP 1.

        An electric heater (``kind`` ``electric_room``, e.g. a heating rod in a water tank)
        turns its electricity into heat one to one, continuously from 0 up to
        ``max_electric_power_w``.
        """
        if source.kind == "electric_room":
            return electric_heater_configuration(source, self._zone(source))
        if source.heat_pump is None:
            raise ValueError(f"Heat source {source.device_id} has no heat pump configuration.")
        hint_missing_start_loss(source.device_id, source.heat_pump)
        return source.heat_pump

    def _zone(self, source: HeatSourceSettings) -> ThermalZoneSettings:
        """Return the enabled zone of a heat source."""
        if source.kind == "heat_pump" and source.heat_pump is None:
            raise ValueError(
                f"Heat source {source.device_id} is a heat pump without a performance map; "
                "only heat pumps with a performance map and electric heaters are planned."
            )
        if len(source.zone_ids) != 1:
            raise ValueError(
                f"Heat source {source.device_id} needs exactly one zone in zone_ids, "
                f"has {len(source.zone_ids)}."
            )
        zone_id = source.zone_ids[0]
        zone = self.config.thermal.zones.get(zone_id)
        if zone is None or not zone.enabled:
            raise ValueError(
                f"Thermal zone {zone_id!r} of heat source {source.device_id} is not configured "
                "or not enabled (thermal.zones)."
            )
        return zone

    async def _history(
        self, key: Optional[str], what: str, hours: int, until: datetime
    ) -> list[MeasurementSample]:
        """Read the samples of a measurement channel up to a moment."""
        if key is None:
            raise ValueError(f"A measurement key for {what} is required.")
        try:
            return await self.measurement.get_samples(
                key, until - to_duration(hours * 3600), until + to_duration(1)
            )
        except ValueError as exc:
            raise ValueError(f"Measurement {what} ({key!r}): {exc}") from exc

    async def _occupied_band(
        self, zone: ThermalZoneSettings, configured: ThermalComfortBand
    ) -> ThermalComfortBand:
        """Move the occupied band with the room target the user set, when a fresh one exists.

        A missing, stale or implausible value leaves the configured band: the preparation of a
        planning never fails because of it.
        """
        key = zone.target_measurement_key
        if key is None:
            return configured
        try:
            samples = await self.measurement.get_samples(
                key,
                self.grid.observation - to_duration(zone.target_max_age_seconds),
                self.grid.observation + to_duration(1),
            )
            target = latest_measurement(
                samples, self.grid.observation, zone.target_max_age_seconds
            ).value
        except ValueError as exc:
            logger.debug("Room target of zone {} not used: {}", zone.zone_id, exc)
            return configured
        floor = zone.absence_minimum_temperature_c or DEFAULT_ABSENCE_MINIMUM_C
        if target is None or not floor <= target <= MAX_ROOM_TARGET_C:
            logger.debug("Room target {} of zone {} out of range, not used", target, zone.zone_id)
            return configured
        shift = target - configured.target_temperature_c
        return ThermalComfortBand(
            min_temperature_c=max(floor, configured.min_temperature_c + shift),
            target_temperature_c=target,
            max_temperature_c=max(configured.max_temperature_c, target),
        )

    async def _calibrated_model(
        self,
        source: HeatSourceSettings,
        zone: ThermalZoneSettings,
        prior: ThermalBuildingRC2Parameters,
    ) -> ThermalBuildingRC2Parameters:
        """Return the building model to plan with: the last admitted fit, else the prior.

        Refits when the last attempt is older than ``refit_hours``. A failure is logged and
        never stops the planning.
        """
        settings = zone.calibration
        if settings is None:
            return prior
        now = self.grid.observation
        store = ThermalCalibrationStore(Path(self.config.general.data_folder_path) / STORE_NAME)
        attempted = store.attempted_at(zone.zone_id)
        due = attempted is None or (
            now.timestamp() - attempted.timestamp() >= settings.refit_hours * 3600
        )
        if due:
            model: Optional[ThermalBuildingRC2Parameters] = None
            error: Optional[float] = None
            reason: Optional[str] = None
            try:
                if zone.distribution is not None and not isinstance(
                    zone.distribution, DirectDistributionSettings
                ):
                    raise ValueError(
                        "calibration fits the direct room model; with an air or water "
                        "distribution configure model_parameters without the delay of the "
                        "distribution"
                    )
                if source.thermal_power_measurement_key is None:
                    raise ValueError(
                        f"heat source {source.device_id} has no thermal_power_measurement_key"
                    )
                start = now - to_duration(settings.days * 86400)

                async def samples(key: Optional[str], what: str) -> list[MeasurementSample]:
                    return measured_samples(
                        await self._history(key, what, settings.days * 24, now), now
                    )

                model, error = fit_zone_model(
                    prior,
                    await samples(zone.room_temperature_measurement_key, "room temperature"),
                    await samples(zone.outdoor_temperature_measurement_key, "outdoor temperature"),
                    await samples(source.thermal_power_measurement_key, "delivered heat"),
                    start=start,
                    end=now,
                    settings=settings,
                )
            except (ValueError, ArithmeticError) as exc:
                reason = str(exc)
            record_attempt(store, zone.zone_id, now, model, error, reason)
            try:
                store.save()
            except OSError as exc:
                logger.warning("Thermal calibration not saved: {}", exc)
        return store.model(zone.zone_id) or prior

    async def _outside_history(
        self, zone: ThermalZoneSettings, hours: int, until: datetime
    ) -> list[MeasurementSample]:
        """Return the temperature history around the zone: measured outdoor or the ambient.

        With ``ambient_temperature_c`` and no outdoor measurement the constant ambient stands
        for the whole history (one value every 5 minutes).
        """
        if (
            zone.ambient_temperature_c is not None
            and zone.outdoor_temperature_measurement_key is None
        ):
            start = until - to_duration(hours * 3600)
            count = hours * 12 + 1
            return [
                MeasurementSample(
                    date_time=start + to_duration(i * 300),
                    key="ambient",
                    value=float(zone.ambient_temperature_c),
                )
                for i in range(count)
            ]
        return measured_samples(
            await self._history(
                zone.outdoor_temperature_measurement_key,
                f"outdoor temperature of zone {zone.zone_id}",
                hours,
                until,
            ),
            until,
        )

    def _surroundings(
        self, zone: ThermalZoneSettings, model: ThermalBuildingRC2Parameters, outdoor: np.ndarray
    ) -> Optional[np.ndarray]:
        """Return the temperature the zone loses heat to per slot, None for the outdoor one.

        A heat draw ``D`` [W] acts like a lower surrounding temperature:
        ``T_around - D / UA`` with the heat loss coefficient ``UA`` of the room node.
        """
        if zone.ambient_temperature_c is None and zone.heat_draw_w is None:
            return None
        around = (
            np.full(len(outdoor), float(zone.ambient_temperature_c))
            if zone.ambient_temperature_c is not None
            else np.asarray(outdoor, dtype=float).copy()
        )
        if zone.heat_draw_w is not None:
            ua_w_per_k = model.room_loss_per_hour * 1000.0 / model.heat_gain_kelvin_per_kwh
            timezone = self.config.general.timezone or "UTC"
            for slot in range(len(around)):
                hour = to_datetime(self.grid.slot_start(slot), in_timezone=timezone).hour
                around[slot] -= zone.heat_draw_w[hour] / ua_w_per_k
        return around

    async def _with_periodic_minimum(
        self, zone: ThermalZoneSettings, bands: list[ThermalComfortBand]
    ) -> list[ThermalComfortBand]:
        """Raise the comfort minimum of one slot to the periodic temperature when it is due."""
        periodic = zone.periodic_minimum
        if periodic is None:
            return bands
        grid = self.grid
        now = grid.observation
        lookback = int(math.ceil(periodic.interval_days * 24))
        samples = measured_samples(
            await self._history(
                zone.room_temperature_measurement_key,
                f"temperature of zone {zone.zone_id}",
                lookback,
                now,
            ),
            now,
        )
        threshold = periodic.temperature_c - periodic.reached_tolerance_c
        reached = [
            row.date_time.timestamp()
            for row in samples
            if row.value is not None and math.isfinite(row.value) and row.value >= threshold
        ]
        # Without a measured cycle within the interval the cycle is due now.
        due = max(reached) + periodic.interval_days * 86400 if reached else now.timestamp()
        timezone = self.config.general.timezone or "UTC"
        starts = [
            to_datetime(grid.slot_start(slot), in_timezone=timezone) for slot in range(len(bands))
        ]
        overdue = due <= now.timestamp()
        earliest = now.timestamp() if overdue else due - 86400
        latest = now.timestamp() + periodic.overdue_hours * 3600 if overdue else math.inf
        target = next(
            (
                slot
                for slot, start in enumerate(starts)
                if start.hour == periodic.hour and earliest <= start.timestamp() <= latest
            ),
            None,
        )
        if target is None and overdue:
            # No slot at the preferred hour within the overdue window: the last slot in it.
            inside = [slot for slot, start in enumerate(starts) if start.timestamp() <= latest]
            target = inside[-1] if inside else None
        if target is None:
            return bands
        band = bands[target]
        logger.info(
            "Thermal zone {}: periodic minimum {} degC planned for {} (due {}).",
            zone.zone_id,
            periodic.temperature_c,
            starts[target],
            to_datetime(due, in_timezone=timezone),
        )
        raised = list(bands)
        raised[target] = ThermalComfortBand(
            min_temperature_c=max(band.min_temperature_c, periodic.temperature_c),
            target_temperature_c=max(band.target_temperature_c, periodic.temperature_c),
            max_temperature_c=max(band.max_temperature_c, periodic.temperature_c),
        )
        return raised

    async def _device(self, source: HeatSourceSettings) -> ThermalDeviceInfo:
        """Build the thermal device of one heat source."""
        grid = self.grid
        zone = self._zone(source)
        hp = self._heat_pump(source)
        profile = hp.resolve_profile()
        model = zone.model_parameters
        if not isinstance(model, ThermalBuildingRC2Parameters):
            raise ValueError(
                f"Thermal zone {zone.zone_id!r} needs calibrated building parameters in "
                "thermal.zones.<zone>.model_parameters (room_loss_per_hour, "
                "room_mass_exchange_per_hour, mass_capacity_ratio, heat_gain_kelvin_per_kwh); "
                "learned parameters are not stored in the configuration."
            )
        model = await self._calibrated_model(source, zone, model)
        occupied = zone.comfort
        if occupied is None:
            raise ValueError(f"Thermal zone {zone.zone_id!r} needs a comfort band (thermal.zones).")
        occupied = await self._occupied_band(zone, occupied)
        distribution = zone.distribution or DirectDistributionSettings()
        slots = grid.control_slots
        observation = grid.observation
        age = self.config.thermal.measurement_max_age_seconds
        history_hours = zone.state_history_hours

        outdoor = await read_series(self.prediction, grid, "weather_temp_air")
        outdoor = outdoor[grid.first : grid.first + slots]
        if len(outdoor) < slots or not np.all(np.isfinite(outdoor)):
            raise ValueError(
                "The weather forecast lacks the outdoor temperature (weather_temp_air) for the "
                "control horizon; configure a weather provider that covers it."
            )
        values = await read_series(self.prediction, grid, "weather_relative_humidity")
        values = values[grid.first : grid.first + slots]
        humidity: Optional[np.ndarray] = (
            values if len(values) == slots and np.all(np.isfinite(values)) else None
        )

        delivery = self._delivery(hp, outdoor, occupied.target_temperature_c)
        source_temperature = await self._source_temperature(hp, profile.heat_pump_type, slots, age)

        room = measured_samples(
            await self._history(
                zone.room_temperature_measurement_key,
                f"room temperature of zone {zone.zone_id}",
                history_hours,
                observation,
            ),
            observation,
        )
        outside = await self._outside_history(zone, history_hours, observation)
        power = measured_samples(
            await self._history(
                source.electric_power_measurement_key,
                f"electric power of heat source {source.device_id}",
                history_hours,
                observation,
            ),
            observation,
        )
        initial = await self._initial_state(
            source, zone, model, distribution, room, outside, power, delivery, source_temperature
        )
        running = self._operating_state(source, power)
        forecast = await self._presence(zone)
        protection_floor = (
            zone.absence_minimum_temperature_c
            if zone.absence_minimum_temperature_c is not None
            else DEFAULT_ABSENCE_MINIMUM_C
        )
        bands = [occupied] * slots
        protection: float | np.ndarray = protection_floor
        comfort_shortfall_c: float | None = None
        raw_probability: tuple[float | None, ...] | None = None
        probability: np.ndarray | None = None
        weight: np.ndarray | None = None
        reference_room: float | None = None
        if forecast is not None:
            raw_probability, probability, away_quarters = self._slot_presence(*forecast)
            weight = self._under_weight(probability, source)
            absence = reported_absence_band(
                occupied, zone.unoccupied_comfort, zone.absence_minimum_temperature_c
            )
            # Blend the two thermal references smoothly with the final slot's presence.
            away_target = min(occupied.target_temperature_c, absence.target_temperature_c)
            reference_room = away_target + probability[-1] * (
                occupied.target_temperature_c - away_target
            )
            floor = min(protection_floor, occupied.min_temperature_c)
            occupied_max = occupied.max_temperature_c
            away_max = (
                zone.unoccupied_comfort.max_temperature_c
                if zone.unoccupied_comfort is not None
                else occupied_max
            )
            if zone.allow_warm_coasting:
                away_max = max(away_max, occupied_max)
            # Interpolate the ceiling smoothly. Reported absences retain their explicit band.
            ceilings = away_max + probability * (occupied_max - away_max)
            reported_away = away_quarters == grid.interval_seconds // 900
            # A mixed hour must satisfy the protective minimum of each quarter.
            protection = np.full(slots, floor)
            protection[away_quarters > 0] = max(floor, absence.min_temperature_c)
            protection[reported_away] = absence.min_temperature_c
            bands = [
                absence
                if away
                else ThermalComfortBand(
                    min_temperature_c=lower,
                    target_temperature_c=min(max(occupied.target_temperature_c, lower), upper),
                    max_temperature_c=upper,
                )
                for away, lower, upper in zip(
                    reported_away, protection, np.maximum(ceilings, protection), strict=True
                )
            ]
            # The occupied minimum is priced independently of the executor's operating band.
            comfort_shortfall_c = occupied.min_temperature_c
        bands = await self._with_periodic_minimum(zone, bands)
        params = build_thermal_device(
            model,
            distribution,
            profile,
            outdoor_c=outdoor,
            surroundings_c=self._surroundings(zone, model, outdoor),
            comfort_bands=bands,
            comfort_shortfall_c=comfort_shortfall_c,
            initial_temperature_c=initial,
            delivery_temperature_c=delivery,
            slot_seconds=float(grid.interval_seconds),
            first_slot_fraction=grid.first_slot_fraction,
            electrical=hp.electrical,
            initial_running=running,
            source_temperature_c=source_temperature,
            relative_humidity=humidity,
            blocked=self._blocked(source.device_id),
            defrost=hp.defrost,
            protection_min_c=protection,
            reference_room_c=reference_room,
            max_electric_power_w=source.max_electric_power_w,
            under_weight=weight,
            name=source.device_id,
        )
        return ThermalDeviceInfo(
            source_id=source.device_id,
            zone_id=zone.zone_id,
            params=params,
            bands=tuple(bands),
            comfort_eur_per_kh=source.comfort_penalty_eur_per_kh,
            protection_eur_per_kh=source.protection_penalty_eur_per_kh,
            presence_probability=raw_probability,
            presence_comfort_weight=probability,
        )

    def _delivery(self, hp: Any, outdoor: np.ndarray, target_c: float) -> np.ndarray:
        """Return the delivery rating temperature per slot: heating curve or fixed value."""
        if hp.heating_curve is not None:
            return np.array(
                [
                    evaluate_water_heating_curve(
                        hp.heating_curve, WeatherDataRecord(weather_temp_air=float(t)), target_c
                    ).flow_temperature_c
                    for t in outdoor
                ]
            )
        if hp.delivery_temperature_c is not None:
            return np.full(len(outdoor), float(hp.delivery_temperature_c))
        raise ValueError(
            "Configure a delivery rating temperature or a water heating curve of the heat pump."
        )

    async def _source_temperature(
        self, hp: Any, heat_pump_type: str, slots: int, age: int
    ) -> Optional[np.ndarray]:
        """Return the source temperature per slot of water or brine sources, None for air."""
        if heat_pump_type.startswith("air_to_"):
            return None
        value = hp.source_temperature_c
        if value is None and hp.source_temperature_measurement_key is not None:
            samples = await self._history(
                hp.source_temperature_measurement_key,
                "source temperature of the heat pump",
                1,
                self.grid.observation,
            )
            value = latest_measurement(samples, self.grid.observation, age).value
        if value is None:
            raise ValueError(
                "Water and brine heat pumps need a source temperature: set "
                "heat_pump.source_temperature_c or a measurement key for it."
            )
        return np.full(slots, float(value))

    async def _initial_state(
        self,
        source: HeatSourceSettings,
        zone: ThermalZoneSettings,
        model: ThermalBuildingRC2Parameters,
        distribution: Any,
        room: list[MeasurementSample],
        outside: list[MeasurementSample],
        power: list[MeasurementSample],
        delivery: np.ndarray,
        source_temperature: Optional[np.ndarray],
    ) -> np.ndarray:
        """Estimate the temperatures at the run time from the measured history."""
        grid = self.grid
        now = grid.observation
        age = self.config.thermal.measurement_max_age_seconds
        hp = self._heat_pump(source)
        profile = hp.resolve_profile()
        heat_pump_size_w = max_heat_w(profile)
        current_power = _latest(power, now, age, f"the electric power of {source.device_id}")
        current_outside = _latest(outside, now, age, f"the outdoor temperature of {zone.zone_id}")
        heat_history: Optional[list[MeasurementSample]] = None
        if source.thermal_power_measurement_key is not None:
            heat_history = measured_samples(
                await self._history(
                    source.thermal_power_measurement_key,
                    f"delivered heat of heat source {source.device_id}",
                    zone.state_history_hours,
                    now,
                ),
                now,
            )
            threshold = source.thermal_power_idle_electric_threshold_w
            if threshold is not None:
                electric = sample_values(power, [row.date_time for row in heat_history], age)
                heat_history = [
                    row.model_copy(
                        update={
                            "value": None
                            if value is None
                            else (0.0 if value <= threshold else row.value)
                        }
                    )
                    for row, value in zip(heat_history, electric)
                ]
            heat = _latest(
                heat_history, now, age, f"the delivered heat of {source.device_id}"
            ).value
            # Negative delivered heat is a defrost that takes heat from the room: it counts,
            # but not more than the heat pump delivers at most (a sensor error otherwise).
            if heat is None or not math.isfinite(heat):
                raise ValueError("Delivered heat input must be fresh and finite.")
            if heat < -heat_pump_size_w:
                raise ValueError(
                    f"Delivered heat input {heat:.0f} W is below the plausible minimum "
                    f"{-heat_pump_size_w:.0f} W (the size of the heat pump, sensor error)."
                )
            input_override = heat
        else:
            record = WeatherDataRecord(weather_temp_air=current_outside.value)
            current_source = None if source_temperature is None else float(source_temperature[0])
            try:
                estimate = infer_thermal_power_from_electric(
                    profile,
                    record,
                    float(delivery[0]),
                    max(0.0, current_power.value or 0.0),
                    hp.electrical,
                    source_temperature_c=current_source,
                )
            except ValueError as exc:
                raise ValueError(
                    f"The delivered heat of {source.device_id} cannot be inferred from its "
                    f"electric power ({exc}); bind a delivered heat measurement in "
                    "devices.heat_sources.<source>.thermal_power_measurement_key."
                ) from exc
            input_override = estimate.thermal_power_w
        air = isinstance(distribution, AirDistributionSettings)
        room_now = _latest(room, now, age, f"the room temperature of {zone.zone_id}")
        anchor = room_now.date_time if air else now
        try:
            state, _ = estimate_thermal_state(
                model,
                room,
                outside,
                power,
                now=anchor,
                start=anchor,
                max_age_seconds=age,
                minimum_history_hours=zone.minimum_state_history_hours,
                negative_idle_tolerance_w=source.idle_power_tolerance_w,
                model_input_power_w=input_override,
                model_input_history=heat_history,
                room_observation_window_seconds=zone.state_room_observation_window_seconds,
                min_model_input_w=-heat_pump_size_w,
            )
        except ValueError as exc:
            raise ValueError(
                f"The thermal state of zone {zone.zone_id!r} cannot be estimated: {exc}"
            ) from exc
        values = [state.room_temperature_c, state.mass_temperature_c]
        if air:
            key = zone.distribution_measurements.air_temperature_measurement_key
            if key is None:
                raise ValueError(
                    f"Thermal zone {zone.zone_id!r} has an air distribution and needs "
                    "distribution_measurements.air_temperature_measurement_key."
                )
            samples = await self._history(
                key, f"air temperature of zone {zone.zone_id}", zone.state_history_hours, now
            )
            air_sample = _latest(samples, anchor, age, f"the air temperature of {zone.zone_id}")
            if air_sample.value is None:
                raise ValueError(f"The air temperature measurement {key!r} has no value.")
            values.append(float(air_sample.value))
        if isinstance(distribution, WaterDistributionSettings):
            values.extend(await self._water_state(zone, distribution, room, values, now, age))
        return np.array(values, dtype=float)

    async def _water_state(
        self,
        zone: ThermalZoneSettings,
        distribution: WaterDistributionSettings,
        room: list[MeasurementSample],
        building: list[float],
        now: datetime,
        age: int,
    ) -> list[float]:
        """Return the water, emitter (and buffer) temperatures at the run time.

        The water node is the bound water temperature (the measurement must mean the mixed
        loop temperature of the model, e.g. the return). The emitter is measured when a sensor
        is bound, else estimated from the room and water history with the emitter observer
        (``distribution_observer``). A buffer needs its measurement.
        """
        bindings = zone.distribution_measurements
        name = zone.zone_id

        async def latest(key: Optional[str], what: str) -> float:
            if key is None:
                raise ValueError(
                    f"Thermal zone {name!r} has a water distribution and needs "
                    f"distribution_measurements.{what}_temperature_measurement_key."
                )
            samples = await self._history(
                key, f"{what} temperature of zone {name}", zone.state_history_hours, now
            )
            sample = _latest(samples, now, age, f"the {what} temperature of {name}")
            if sample.value is None:
                raise ValueError(f"The {what} temperature measurement {key!r} has no value.")
            return float(sample.value)

        water_key = bindings.water_temperature_measurement_key
        water = await latest(water_key, "water")
        if bindings.emitter_temperature_measurement_key is not None:
            emitter = await latest(bindings.emitter_temperature_measurement_key, "emitter")
        else:
            observer = zone.distribution_observer
            if observer is None:
                raise ValueError(
                    f"Thermal zone {name!r} has a water distribution without an emitter "
                    "measurement; configure distribution_observer to estimate it."
                )
            water_history = measured_samples(
                await self._history(
                    water_key,
                    f"water temperature of zone {name}",
                    zone.state_history_hours,
                    now,
                ),
                now,
            )
            bounds = distribution.emitter_temperature_bounds
            estimate = estimate_emitter_temperature(
                room,
                water_history,
                now=now,
                capacity_j_per_k=distribution.emitter_capacity_j_per_k,
                water_conductance_w_per_k=distribution.water_to_emitter_conductance_w_per_k,
                room_conductance_w_per_k=distribution.emitter_to_room_conductance_w_per_k,
                minimum_temperature_c=min(bounds.min_temperature_c, building[0]),
                maximum_temperature_c=bounds.max_temperature_c,
                maximum_initial_uncertainty_c=observer.maximum_emitter_uncertainty_c,
                max_age_seconds=age,
                minimum_history_hours=zone.minimum_state_history_hours,
                maximum_steps=observer.maximum_steps,
            )
            emitter = estimate.temperature_c
        values = [water, emitter]
        if distribution.buffer is not None:
            values.append(await latest(bindings.buffer_temperature_measurement_key, "buffer"))
        return values

    def _operating_state(self, source: HeatSourceSettings, power: list[MeasurementSample]) -> bool:
        """Return whether the heat source was running before slot 0.

        It counts as running when its electric power is at or above its standby power plus the
        larger of half its minimum electric power and ``RUNNING_THRESHOLD_FLOOR_W``.
        """
        hp = self._heat_pump(source)
        threshold = (hp.electrical.standby_power_w or 0.0) + max(
            0.5 * source.min_electric_power_w, RUNNING_THRESHOLD_FLOOR_W
        )
        rows = [
            (row.date_time.timestamp(), row.value >= threshold)
            for row in power
            if row.value is not None and math.isfinite(row.value)
        ]
        if not rows:
            raise ValueError(
                f"No electric power measurement of heat source {source.device_id} to tell "
                "whether it was running."
            )
        return rows[-1][1]

    async def _presence(
        self, zone: ThermalZoneSettings
    ) -> Optional[tuple[list[PresenceEstimate], int]]:
        """Return the presence estimates per quarter hour and the index of the first on the grid.

        None without a presence forecast for the zone. One forecast serves the whole run.
        """
        grid = self.grid
        if zone.presence_area_id is None or self.config.presence.provider != "PresenceHistory":
            return None
        if zone.zone_id in self._forecast:
            return self._forecast[zone.zone_id]
        provider = self.prediction.provider_by_id("PresenceHistory")
        first_quarter = _quarter_start(grid.observation)
        start_index = max(int((first_quarter.timestamp() - grid.start.timestamp()) // 900), 0)
        total = grid.control_slots * (grid.interval_seconds // 900)
        if total - start_index > 288:
            raise ValueError(
                "The presence forecast covers at most 288 quarter hours (72 h); "
                "shorten the control horizon."
            )
        starts: list[datetime] = [
            to_datetime(grid.start.timestamp() + i * 900, in_timezone="UTC")
            for i in range(start_index, total)
        ]
        if not starts:
            raise ValueError("The presence observation is outside the thermal control horizon.")
        presence = self.config.presence
        settings = PresenceCommonSettings.model_validate(
            {
                **presence.model_dump(),
                "absence_delay_seconds": max(
                    presence.absence_delay_seconds, self.config.thermal.absence_delay_seconds
                ),
                "sample_max_age_seconds": min(
                    presence.sample_max_age_seconds, self.config.thermal.presence_max_age_seconds
                ),
            }
        )
        # Evaluate the current, partly elapsed slot at the actual observation time.
        # Reusing the next quarter can lose immediate sensor presence or absence.
        starts[0] = grid.observation
        estimates: list[PresenceEstimate] = await provider.forecast_zone(
            zone.presence_area_id,
            now=grid.observation,
            starts=starts,
            first_interval_end=first_quarter + to_duration(900),
            settings=settings,
            publish=False,
            absences=self.absences,
        )
        self._forecast[zone.zone_id] = (estimates, start_index)
        return estimates, start_index

    def _quarters(self, slot: int, start_index: int, count: int) -> list[int]:
        """Return the indices of the quarter hours of a slot; the passed ones take the first ahead."""
        per_slot = self.grid.interval_seconds // 900
        return [
            min(max(q - start_index, 0), count - 1)
            for q in range(slot * per_slot, (slot + 1) * per_slot)
        ]

    def _slot_presence(
        self, estimates: list[PresenceEstimate], start_index: int
    ) -> tuple[tuple[Optional[float], ...], np.ndarray, np.ndarray]:
        """Return forecast probabilities, effective weights and reported-away quarter counts."""
        allow_provisional = self.config.presence.allow_provisional_setback

        def comfort_probability(estimate: PresenceEstimate) -> float:
            if estimate.source in ("reported_absence", "manual_away"):
                return 0.0
            if (
                estimate.source in ("reported_return", "manual_comfort", "unknown")
                or estimate.probability is None
                or (estimate.history_is_provisional and not allow_provisional)
            ):
                return 1.0
            return estimate.probability

        raw = []
        effective = []
        away_quarters = []
        for slot in range(self.grid.control_slots):
            rows = [estimates[q] for q in self._quarters(slot, start_index, len(estimates))]
            values = [row.probability for row in rows if row.probability is not None]
            raw.append(max(values) if len(values) == len(rows) else None)
            # Preserve the strictest quarter in a coarser slot, including definite returns.
            effective.append(max(comfort_probability(row) for row in rows))
            away_quarters.append(sum(row.source == "reported_absence" for row in rows))
        return tuple(raw), np.array(effective), np.array(away_quarters)

    @staticmethod
    def _under_weight(probability: np.ndarray, source: HeatSourceSettings) -> np.ndarray:
        """Apply the configured shortfall tier prices to the effective presence probability."""
        price = max(source.comfort_penalty_eur_per_kh, 1e-12)
        prices = (
            source.shortfall_price_first_eur_per_kh,
            source.shortfall_price_second_eur_per_kh,
            source.comfort_penalty_eur_per_kh,
        )
        ratios = [min(p / price, 1.0) for p in prices]
        return probability[:, None] * np.array(ratios)[None, :]
