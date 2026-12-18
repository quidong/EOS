"""Heat pumps with a water distribution (underfloor heating) in the planning.

The heat of the source enters the water loop, the emitter (screed) passes it to the room. The
water temperature is measured, the emitter is measured or estimated with the emitter observer.
"""

from typing import Any

import numpy as np
import pytest
import test_planningrequestthermal as t
import test_searchscenarios as sc
from test_planningrequestthermal import thermal_world_fixture  # noqa: F401
from test_requestfixtures import BATTERY, resolve_task

from akkudoktoreos.devices.heatpump import HeatPumpProfile
from akkudoktoreos.optimization.planner import run_planning
from akkudoktoreos.thermal.planninginput import build_thermal_device
from akkudoktoreos.thermal.thermaldistribution import WaterDistributionSettings
from akkudoktoreos.thermal.thermalmodels import ThermalComfortBand

WATER_PROFILE = HeatPumpProfile.model_validate(
    {
        **sc.HEAT_PROFILE.model_dump(mode="json"),
        "profile_id": "scenario_air_to_water",
        "heat_pump_type": "air_to_water",
        "cop_points": [
            {"outdoor_temperature_c": o, "delivery_temperature_c": d, "cop": c}
            for o, d, c in [(-20, 25, 2.6), (20, 25, 6.0), (-20, 45, 1.9), (20, 45, 3.8)]
        ],
        "thermal_max_points": [
            {"outdoor_temperature_c": o, "delivery_temperature_c": d, "thermal_power_w": 6000.0}
            for o in (-20, 20)
            for d in (25, 45)
        ],
        "thermal_min_points": [
            {"outdoor_temperature_c": o, "delivery_temperature_c": d, "thermal_power_w": 1500.0}
            for o in (-20, 20)
            for d in (25, 45)
        ],
    }
)
UNDERFLOOR: dict[str, Any] = {
    "kind": "water",
    "emitter_type": "underfloor",
    "water_capacity_j_per_k": 600_000.0,
    "emitter_capacity_j_per_k": 20_000_000.0,
    "water_to_emitter_conductance_w_per_k": 1500.0,
    "emitter_to_room_conductance_w_per_k": 900.0,
    "water_temperature_bounds": {"min_temperature_c": 15.0, "max_temperature_c": 45.0},
    "emitter_temperature_bounds": {"min_temperature_c": 15.0, "max_temperature_c": 32.0},
    "circulation_operation": "fixed_entire_horizon",
    "pump_electric_power_w": 25.0,
    "pump_electricity_included_in_cop": False,
}
BAND = ThermalComfortBand(min_temperature_c=20.0, target_temperature_c=21.0, max_temperature_c=23.0)


def test_a_water_distribution_gives_four_states_and_heats_the_water() -> None:
    unit = build_thermal_device(
        building=sc.HEAT_BUILDING,
        distribution=WaterDistributionSettings.model_validate(UNDERFLOOR),
        profile=WATER_PROFILE,
        outdoor_c=np.full(24, 0.0),
        comfort_bands=[BAND] * 24,
        initial_temperature_c=[20.5, 20.5, 28.0, 24.0],
        delivery_temperature_c=35.0,
        slot_seconds=3600,
    )
    assert unit.states == 4
    # Heat enters the water node only; the room warms through the emitter.
    np.testing.assert_allclose(unit.dynamics_b[0][2], unit.dynamics_b[0].max())
    assert unit.dynamics_b[0][0] < unit.dynamics_b[0][2]
    # The circulation pump counts in every slot.
    assert unit.fixed_power_w is not None
    assert float(unit.fixed_power_w[0]) == pytest.approx(25.0)


def test_a_water_distribution_needs_a_heat_pump_that_heats_water() -> None:
    with pytest.raises(ValueError, match="heats water"):
        build_thermal_device(
            building=sc.HEAT_BUILDING,
            distribution=WaterDistributionSettings.model_validate(UNDERFLOOR),
            profile=sc.HEAT_PROFILE,
            outdoor_c=np.full(4, 0.0),
            comfort_bands=[BAND] * 4,
            initial_temperature_c=[20.5, 20.5, 28.0, 24.0],
            delivery_temperature_c=35.0,
            slot_seconds=3600,
        )


def _devices() -> dict[str, Any]:
    source = {
        **t.SOURCE,
        "heat_pump": {
            "custom_profile": WATER_PROFILE.model_dump(mode="json"),
            "delivery_temperature_c": 35.0,
            "electrical": sc.HEAT_ELECTRICAL.model_dump(mode="json"),
        },
        "max_electric_power_w": 3000,
    }
    return {
        "batteries": {"bat1": BATTERY},
        "inverters": {
            "inv1": {"battery_id": "bat1", "profile_adjustment": {"nominal_power_w": 8000}}
        },
        "heat_sources": {"hp1": source},
    }


def _water_zone(**changes: Any) -> dict[str, Any]:
    zone = {
        "distribution": UNDERFLOOR,
        "distribution_measurements": {"water_temperature_measurement_key": "water-temp"},
        "distribution_observer": {"maximum_emitter_uncertainty_c": 2.0},
        **changes,
    }
    return t.with_zone(**zone)


@pytest.mark.asyncio
async def test_the_planning_estimates_the_screed_and_plans_the_water_loop(
    config_eos: Any, thermal_world: dict[str, Any]
) -> None:
    thermal_world["series"]["water-temp"] = t.history(27.0)
    task = await resolve_task(config_eos, _devices(), {"bat1": 50}, extra=_water_zone())
    assert len(task.thermal) == 1
    unit = task.thermal[0].params
    assert unit.states == 4
    room, mass, water, emitter = (float(v) for v in unit.initial_temperature_c)
    assert water == pytest.approx(27.0)
    # Held at 27 degC water and 20.8 degC room for hours: the emitter lies between them.
    assert room < emitter < water
    outcome = run_planning(task)
    thermal = outcome.result.thermal
    assert thermal is not None
    heat = thermal.heat_w[0]
    assert np.all(heat >= 0) and float(heat.sum()) > 0
    temperatures = thermal.temperature_c[0]
    assert temperatures.shape[1] == 4


@pytest.mark.asyncio
async def test_a_measured_emitter_is_used(
    config_eos: Any, thermal_world: dict[str, Any]
) -> None:
    thermal_world["series"]["water-temp"] = t.history(27.0)
    thermal_world["series"]["screed-temp"] = t.history(23.5)
    zone = _water_zone(
        distribution_measurements={
            "water_temperature_measurement_key": "water-temp",
            "emitter_temperature_measurement_key": "screed-temp",
        },
        distribution_observer=None,
    )
    task = await resolve_task(config_eos, _devices(), {"bat1": 50}, extra=zone)
    assert float(task.thermal[0].params.initial_temperature_c[3]) == pytest.approx(23.5)


@pytest.mark.asyncio
async def test_a_missing_water_sensor_is_named(
    config_eos: Any, thermal_world: dict[str, Any]
) -> None:
    missing = _water_zone(distribution_measurements={}, distribution_observer=None)
    task = await resolve_task(config_eos, _devices(), {"bat1": 50}, extra=missing)
    assert not task.thermal
    messages = " ".join(w.message for w in task.warnings)
    assert "water_temperature_measurement_key" in messages
