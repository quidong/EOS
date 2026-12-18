"""A water tank with an electric heating rod: ambient, heat draw and a legionella cycle.

The tank is a thermal zone around which the basement has a constant temperature; the tapping
lowers that temperature by draw / heat loss coefficient. The rod is an electric heat source
(COP 1). Once per interval the tank has to reach the legionella temperature; the planning
raises the comfort minimum of one slot at the preferred hour to it.
"""

from typing import Any

import numpy as np
import pytest
import test_planningrequestthermal as t
from test_planningrequestthermal import thermal_world_fixture  # noqa: F401
from test_requestfixtures import BATTERY, resolve_task

from akkudoktoreos.devices.settings.heatsourcesettings import HeatSourceSettings
from akkudoktoreos.optimization.planner import run_planning
from akkudoktoreos.optimization.request.thermal import electric_heater_configuration
from akkudoktoreos.thermal.thermalsettings import ThermalZoneSettings
from akkudoktoreos.utils.datetimeutil import to_datetime

# 190 l of water: 0.22 kWh/K, 1.5 W/K standing loss, a thin wall as the mass node.
TANK_MODEL = {
    "room_loss_per_hour": 1.5 / 220.0,
    "room_mass_exchange_per_hour": 2.0,
    "mass_capacity_ratio": 0.05,
    "heat_gain_kelvin_per_kwh": 1 / 0.22,
}
DRAW = [0.0] * 6 + [400.0, 500.0] + [100.0] * 10 + [300.0, 300.0] + [0.0] * 4


def tank_zone(**changes: Any) -> dict[str, Any]:
    zone = {
        "zone_id": "tank",
        "enabled": True,
        "room_temperature_measurement_key": "tank-temp",
        "model_reference": "tank",
        "model_parameters": TANK_MODEL,
        "comfort": {"min_temperature_c": 20.0, "target_temperature_c": 45.0, "max_temperature_c": 70.0},
        "absence_minimum_temperature_c": 20.0,
        "ambient_temperature_c": 18.0,
        "heat_draw_w": DRAW,
        "periodic_minimum": {"temperature_c": 60.0, "interval_days": 7, "hour": 15},
        **changes,
    }
    return {"thermal": {"measurement_max_age_seconds": 300, "zones": {"tank": zone}}}


ROD = {
    "kind": "electric_room",
    "enabled": True,
    "max_electric_power_w": 3000,
    "electric_power_measurement_key": "rod-power",
    "zone_ids": ["tank"],
}


def devices() -> dict[str, Any]:
    return {
        "batteries": {"bat1": BATTERY},
        "inverters": {
            "inv1": {"battery_id": "bat1", "profile_adjustment": {"nominal_power_w": 8000}}
        },
        "heat_sources": {"rod": ROD},
    }


def test_an_electric_heater_turns_electricity_into_heat_one_to_one() -> None:
    source = HeatSourceSettings.model_validate({**ROD, "device_id": "rod"})
    zone = ThermalZoneSettings.model_validate(tank_zone()["thermal"]["zones"]["tank"])
    profile = electric_heater_configuration(source, zone).resolve_profile()
    assert {p.cop for p in profile.cop_points} == {1.0}
    assert {p.thermal_power_w for p in profile.thermal_max_points} == {3000.0}
    assert profile.thermal_min_points == ()


def test_the_draw_needs_one_value_per_hour() -> None:
    with pytest.raises(ValueError, match="24 non-negative"):
        ThermalZoneSettings.model_validate(
            {**tank_zone()["thermal"]["zones"]["tank"], "heat_draw_w": [100.0] * 23}
        )


@pytest.mark.asyncio
async def test_the_tank_loses_heat_to_the_basement_and_the_draw(
    config_eos: Any, thermal_world: dict[str, Any]
) -> None:
    thermal_world["series"]["tank-temp"] = t.history(48.0)
    thermal_world["series"]["rod-power"] = t.history(0.0)
    task = await resolve_task(config_eos, devices(), {"bat1": 50}, extra=tank_zone())
    assert len(task.thermal) == 1, task.warnings
    unit = task.thermal[0].params
    ua = TANK_MODEL["room_loss_per_hour"] * 1000.0 / TANK_MODEL["heat_gain_kelvin_per_kwh"]
    # Slot 0 starts at 10:00 local time: 100 W draw.
    assert float(unit.outdoor_c[0]) == pytest.approx(18.0 - 100.0 / ua)
    # The night without draw: the basement only.
    hours = [to_datetime(task_slot, in_timezone="Europe/Berlin").hour for task_slot in _starts(task)]
    night = hours.index(2)
    assert float(unit.outdoor_c[night]) == pytest.approx(18.0)


def _starts(task: Any) -> list[Any]:
    grid = task.grid
    return [grid.slot_start(slot) for slot in range(task.problem.slots)]


@pytest.mark.asyncio
async def test_an_overdue_legionella_cycle_is_planned_at_the_preferred_hour(
    config_eos: Any, thermal_world: dict[str, Any]
) -> None:
    thermal_world["series"]["tank-temp"] = t.history(48.0)
    thermal_world["series"]["rod-power"] = t.history(0.0)
    task = await resolve_task(config_eos, devices(), {"bat1": 50}, extra=tank_zone())
    bands = task.thermal[0].bands
    hours = [to_datetime(s, in_timezone="Europe/Berlin").hour for s in _starts(task)]
    raised = [slot for slot, band in enumerate(bands) if band.min_temperature_c >= 60.0]
    assert len(raised) == 1 and hours[raised[0]] == 15
    outcome = run_planning(task)
    thermal = outcome.result.thermal
    assert thermal is not None
    tank = thermal.temperature_c[0][:, 0]
    assert tank[raised[0]] >= 59.9
    # The rod heats before the cycle, never more than its power.
    heat = thermal.heat_w[0]
    assert float(np.max(heat)) <= 3000.0 + 1e-6
    assert float(heat[: raised[0]].sum()) > 0


@pytest.mark.asyncio
async def test_a_recent_cycle_needs_no_new_one(
    config_eos: Any, thermal_world: dict[str, Any]
) -> None:
    series = t.history(48.0)
    series[len(series) // 2] = (series[len(series) // 2][0], 61.0)
    thermal_world["series"]["tank-temp"] = series
    thermal_world["series"]["rod-power"] = t.history(0.0)
    task = await resolve_task(config_eos, devices(), {"bat1": 50}, extra=tank_zone())
    assert all(band.min_temperature_c < 60.0 for band in task.thermal[0].bands)
