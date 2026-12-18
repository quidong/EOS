"""Automatic calibration of the building model of a thermal zone from its measurements.

The configured ``thermal.zones.<zone>.model_parameters`` are the prior. With
``thermal.zones.<zone>.calibration`` set, the planning refits the room model from the
measured room temperature, outdoor temperature and delivered heat of the last days
(``fit_room_model`` of ``thermallearning``, thermal input basis) once the
last fit is older than ``refit_hours``. A fit that passes the held-out admission bound of the
fitting replaces the prior; a failed fit keeps the last admitted model, else the prior. The
admitted models are kept in ``<data folder>/thermal_calibration.json``, never in the
configuration.
"""

import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from loguru import logger
from pydantic import Field

from akkudoktoreos.config.configabc import SettingsBaseModel
from akkudoktoreos.measurement.quality import MeasurementSample
from akkudoktoreos.thermal.thermallearning import fit_room_model, sample_values
from akkudoktoreos.thermal.thermalmodels import ThermalBuildingRC2Parameters
from akkudoktoreos.utils.datetimeutil import DateTime, to_datetime, to_duration

GRID_SECONDS = 300
"""Time grid of the fitting [s]; fit_room_model requires five minutes."""

STORE_NAME = "thermal_calibration.json"


class ThermalCalibrationSettings(SettingsBaseModel):
    """Refit the building model of a zone from its measurements."""

    days: int = Field(
        default=14,
        ge=2,
        le=60,
        description="Days of measurements used for a fit.",
    )
    refit_hours: float = Field(
        default=24.0,
        gt=0,
        le=24 * 14,
        description="A new fit is computed when the last one is older than this [h].",
    )
    sample_max_age_seconds: int = Field(
        default=900,
        ge=60,
        le=7200,
        description=(
            "A measurement holds its value on the fitting grid for at most this long [s]; "
            "older values count as missing."
        ),
    )
    max_change_factor: float = Field(
        default=3.0,
        gt=1,
        description=(
            "A fitted rate that differs from the prior by more than this factor (either "
            "direction) is not admitted; the model stays as it was."
        ),
    )


def _model_dict(model: ThermalBuildingRC2Parameters) -> dict[str, float]:
    return {key: float(value) for key, value in model.model_dump().items()}


class ThermalCalibrationStore:
    """Admitted fits per zone, persisted as JSON."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = {"zones": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.data = {"zones": {}}
        self.data.setdefault("zones", {})

    def save(self) -> None:
        """Write the store atomically."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    def entry(self, zone_id: str) -> dict[str, Any]:
        """Return the entry of a zone (created empty)."""
        return self.data["zones"].setdefault(zone_id, {})

    def model(self, zone_id: str) -> Optional[ThermalBuildingRC2Parameters]:
        """Return the last admitted model of a zone, None without one."""
        stored = self.entry(zone_id).get("model")
        if not stored:
            return None
        try:
            return ThermalBuildingRC2Parameters.model_validate(stored)
        except ValueError:
            return None

    def attempted_at(self, zone_id: str) -> Optional[DateTime]:
        """Return the time of the last fit attempt of a zone."""
        stamp = self.entry(zone_id).get("attempted_at")
        return to_datetime(stamp) if stamp else None


def _within(fitted: float, prior: float, factor: float) -> bool:
    return prior > 0 and fitted > 0 and 1.0 / factor <= fitted / prior <= factor


def fit_zone_model(
    prior: ThermalBuildingRC2Parameters,
    room: list[MeasurementSample],
    outdoor: list[MeasurementSample],
    heat: list[MeasurementSample],
    *,
    start: DateTime,
    end: DateTime,
    settings: ThermalCalibrationSettings,
) -> tuple[ThermalBuildingRC2Parameters, float]:
    """Fit the building model on a five-minute grid between start and end.

    Returns:
        The fitted model and its held-out mean absolute error [K].

    Raises:
        ValueError: If the data does not allow an admitted fit, or a rate leaves the allowed
            band around the prior.
    """
    count = int((end.timestamp() - start.timestamp()) // GRID_SECONDS)
    if count < 288:
        raise ValueError("A fit needs at least one day of measurements.")
    times: list[datetime] = [start + to_duration(i * GRID_SECONDS) for i in range(count)]
    age = settings.sample_max_age_seconds
    result = fit_room_model(
        times,
        sample_values(room, times, age),
        sample_values(outdoor, times, age),
        [None if v is None else max(0.0, v) for v in sample_values(heat, times, age)],
        input_basis="thermal",
    )
    model = result.model
    if not isinstance(model, ThermalBuildingRC2Parameters):
        raise ValueError("The fit did not return a thermal building model.")
    fitted, before = _model_dict(model), _model_dict(prior)
    outside = [k for k in fitted if not _within(fitted[k], before[k], settings.max_change_factor)]
    if outside:
        raise ValueError(
            f"Fitted {', '.join(outside)} differ from the prior by more than a factor of "
            f"{settings.max_change_factor}."
        )
    return model, float(result.heldout_known_input_mae_c)


def record_attempt(
    store: ThermalCalibrationStore,
    zone_id: str,
    now: DateTime,
    model: Optional[ThermalBuildingRC2Parameters],
    error: Optional[float],
    reason: Optional[str],
) -> None:
    """Remember a fit attempt and, if admitted, its model."""
    entry = store.entry(zone_id)
    entry["attempted_at"] = now.isoformat()
    if model is not None and error is not None and math.isfinite(error):
        entry["model"] = _model_dict(model)
        entry["heldout_mae_c"] = round(error, 4)
        entry["fitted_at"] = now.isoformat()
        entry.pop("last_failure", None)
        logger.info("Thermal zone {}: building model refitted ({:.2f} K).", zone_id, error)
    else:
        entry["last_failure"] = reason
        logger.warning("Thermal zone {}: building model not refitted: {}", zone_id, reason)
