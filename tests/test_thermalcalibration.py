"""Automatic calibration of the building model of a thermal zone."""

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from akkudoktoreos.measurement.quality import MeasurementSample
from akkudoktoreos.optimization.request.grid import build_time_grid
from akkudoktoreos.optimization.request.thermal import ThermalResolver
from akkudoktoreos.thermal.thermalcalibration import (
    STORE_NAME,
    ThermalCalibrationSettings,
    ThermalCalibrationStore,
    fit_zone_model,
)
from akkudoktoreos.thermal.thermaldistribution import WaterDistributionSettings
from akkudoktoreos.thermal.thermallearning import rc2_transition
from akkudoktoreos.thermal.thermalmodels import ThermalBuildingRC2Parameters
from akkudoktoreos.utils.datetimeutil import to_datetime, to_duration

NOW = to_datetime("2026-12-18T12:00:00+01:00", in_timezone="Europe/Berlin")
TRUTH = ThermalBuildingRC2Parameters(
    room_loss_per_hour=0.03,
    room_mass_exchange_per_hour=0.4,
    mass_capacity_ratio=3.0,
    heat_gain_kelvin_per_kwh=0.12,
)
PRIOR = ThermalBuildingRC2Parameters(
    room_loss_per_hour=0.02,
    room_mass_exchange_per_hour=0.3,
    mass_capacity_ratio=2.0,
    heat_gain_kelvin_per_kwh=0.1,
)


def house(days: int, model: ThermalBuildingRC2Parameters = TRUTH, noise: float = 0.02) -> dict:
    """Simulate room, outdoor and heat every five minutes up to NOW."""
    rng = np.random.default_rng(7)
    n = days * 288
    step = rc2_transition(model, 300)
    state = np.array([20.5, 20.5])
    rows: dict[str, list[MeasurementSample]] = {"room": [], "out": [], "heat": []}
    for i in range(n):
        stamp = NOW - to_duration((n - i) * 300)
        hour = (i // 12) % 24
        outdoor = 3.0 + 4.0 * math.sin(2 * math.pi * (hour - 9) / 24)
        heat = 6000.0 if hour in (2, 3, 4, 12, 13) else (1500.0 if hour % 3 == 0 else 0.0)
        rows["room"].append(
            MeasurementSample(date_time=stamp, key="room", value=float(state[0] + rng.normal(0, noise)))
        )
        rows["out"].append(MeasurementSample(date_time=stamp, key="out", value=outdoor))
        rows["heat"].append(MeasurementSample(date_time=stamp, key="heat", value=heat))
        state = step[:2, :2] @ state + step[:2, 2] * heat + step[:2, 3] * outdoor
    return rows


def test_the_fit_finds_the_building_of_the_measurements() -> None:
    rows = house(10)
    settings = ThermalCalibrationSettings(days=10)
    model, error = fit_zone_model(
        PRIOR, rows["room"], rows["out"], rows["heat"],
        start=NOW - to_duration(10 * 86400), end=NOW, settings=settings,
    )
    assert error < 0.2
    assert model.room_loss_per_hour == pytest.approx(TRUTH.room_loss_per_hour, rel=0.35)
    assert model.heat_gain_kelvin_per_kwh == pytest.approx(TRUTH.heat_gain_kelvin_per_kwh, rel=0.35)


def test_a_fit_far_from_the_prior_is_not_admitted() -> None:
    rows = house(10)
    tight = ThermalCalibrationSettings(days=10, max_change_factor=1.05)
    with pytest.raises(ValueError, match="differ from the prior"):
        fit_zone_model(
            PRIOR, rows["room"], rows["out"], rows["heat"],
            start=NOW - to_duration(10 * 86400), end=NOW, settings=tight,
        )


def test_without_heating_variation_there_is_no_fit() -> None:
    rows = house(3)
    flat = [row.model_copy(update={"value": 0.0}) for row in rows["heat"]]
    with pytest.raises(ValueError):
        fit_zone_model(
            PRIOR, rows["room"], rows["out"], flat,
            start=NOW - to_duration(3 * 86400), end=NOW, settings=ThermalCalibrationSettings(days=3),
        )


class FakeMeasurement:
    """Samples per key; unknown keys are an error like the real store."""

    def __init__(self, series: dict[str, list[MeasurementSample]]) -> None:
        self.series = series
        self.reads = 0

    async def get_samples(self, key: str, start: Any, end: Any, **_: Any) -> list[MeasurementSample]:
        self.reads += 1
        if key not in self.series:
            raise ValueError(f"No measurement channel definition for {key!r}.")
        return [row for row in self.series[key] if start <= row.date_time < end]


def _zone(calibration: Any) -> Any:
    from akkudoktoreos.thermal.thermalsettings import ThermalZoneSettings

    return ThermalZoneSettings.model_validate(
        {
            "zone_id": "haus",
            "room_temperature_measurement_key": "room",
            "outdoor_temperature_measurement_key": "out",
            "model_parameters": PRIOR.model_dump(),
            "calibration": calibration,
        }
    )


def _source(heat_key: Any = "heat") -> Any:
    from akkudoktoreos.devices.settings.heatsourcesettings import HeatSourceSettings

    return HeatSourceSettings.model_validate(
        {"device_id": "hp", "max_electric_power_w": 3000, "thermal_power_measurement_key": heat_key}
    )


def _resolver(monkeypatch: pytest.MonkeyPatch, series: dict) -> tuple[ThermalResolver, FakeMeasurement]:
    grid = build_time_grid(
        interval_seconds=900, horizon_hours=24, tail_horizon_hours=0,
        prediction_hours=48, start=NOW, observation=NOW,
    )
    fake = FakeMeasurement(series)
    monkeypatch.setattr(ThermalResolver, "measurement", fake)
    resolver = ThermalResolver.__new__(ThermalResolver)
    resolver.grid = grid
    return resolver, fake


@pytest.mark.asyncio
async def test_the_planning_uses_and_stores_the_admitted_fit(
    config_eos: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_eos.merge_settings_from_dict({"general": {"data_folder_path": str(tmp_path)}})
    rows = house(10)
    resolver, fake = _resolver(
        monkeypatch, {"room": rows["room"], "out": rows["out"], "heat": rows["heat"]}
    )
    zone = _zone({"days": 10})
    model = await resolver._calibrated_model(_source(), zone, PRIOR)
    assert model != PRIOR
    assert model.room_loss_per_hour == pytest.approx(TRUTH.room_loss_per_hour, rel=0.35)
    stored = json.loads((tmp_path / STORE_NAME).read_text())
    assert "model" in stored["zones"]["haus"]
    # Within refit_hours no new fit: the stored model, no further reads.
    reads = fake.reads
    again = await resolver._calibrated_model(_source(), zone, PRIOR)
    assert again == model and fake.reads == reads


@pytest.mark.asyncio
async def test_a_failed_fit_keeps_the_prior_and_records_why(
    config_eos: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_eos.merge_settings_from_dict({"general": {"data_folder_path": str(tmp_path)}})
    resolver, _ = _resolver(monkeypatch, {})
    model = await resolver._calibrated_model(_source(heat_key=None), _zone({}), PRIOR)
    assert model == PRIOR
    entry = ThermalCalibrationStore(tmp_path / STORE_NAME).entry("haus")
    assert "thermal_power_measurement_key" in entry["last_failure"]
    # Without calibration settings the prior is used and nothing is stored.
    assert await resolver._calibrated_model(_source(), _zone(None), PRIOR) == PRIOR


@pytest.mark.asyncio
async def test_a_zone_with_a_distribution_is_not_calibrated(
    config_eos: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config_eos.merge_settings_from_dict({"general": {"data_folder_path": str(tmp_path)}})
    resolver, _ = _resolver(monkeypatch, {})
    zone = _zone({}).model_copy(
        update={
            "distribution": WaterDistributionSettings.model_validate(
                {
                    "kind": "water",
                    "emitter_type": "underfloor",
                    "water_capacity_j_per_k": 6e5,
                    "emitter_capacity_j_per_k": 2e7,
                    "water_to_emitter_conductance_w_per_k": 1500.0,
                    "emitter_to_room_conductance_w_per_k": 900.0,
                    "water_temperature_bounds": {"min_temperature_c": 15, "max_temperature_c": 45},
                    "emitter_temperature_bounds": {"min_temperature_c": 15, "max_temperature_c": 32},
                }
            )
        }
    )
    assert await resolver._calibrated_model(_source(), zone, PRIOR) == PRIOR
    entry = ThermalCalibrationStore(tmp_path / STORE_NAME).entry("haus")
    assert "direct room model" in entry["last_failure"]
