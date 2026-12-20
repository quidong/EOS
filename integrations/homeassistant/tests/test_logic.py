"""Decision logic of EOS Control (no Home Assistant needed)."""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

LOGIC = Path(__file__).resolve().parents[1] / "custom_components" / "eos_control" / "logic.py"
spec = importlib.util.spec_from_file_location("eos_control_logic", LOGIC)
assert spec and spec.loader
logic = importlib.util.module_from_spec(spec)
sys.modules["eos_control_logic"] = logic
spec.loader.exec_module(logic)

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 11, 2, 10, 7, tzinfo=TZ)


def solution(
    modes, dhw=None, away=None, zone=None, standby=None, generated=NOW - timedelta(minutes=5)
):
    start = NOW.replace(minute=0)
    data = {}
    for i, mode in enumerate(modes):
        t = (start + timedelta(minutes=15 * i)).isoformat()
        row = {"hp1_heating_mode": float(mode), "hp1_dhw_mode": float((dhw or [0] * len(modes))[i])}
        if away is not None:
            row["hp1_away"] = float(away[i])
        if zone is not None:
            row["hp1_zone_setback"] = float(zone[i])
        if standby is not None:
            row["hp1_standby"] = float(standby[i])
        data[t] = row
    return {"generated_at": generated.isoformat(), "solution": {"data": data}}


def rooms(*temps, lower=19.5, upper=23.5, **kw):
    return [
        logic.RoomState(name=f"r{i}", temperature=t, lower_c=lower, upper_c=upper, **kw)
        for i, t in enumerate(temps)
    ]


def run(modes, room_list=None, settings=None, **kw):
    plan_kw = {k: kw.pop(k) for k in ("dhw", "away", "zone", "standby", "generated") if k in kw}
    data = logic.ControlInput(
        now=kw.pop("now", NOW),
        plan=logic.parse_plan(solution(modes, **plan_kw), "hp1"),
        rooms=room_list if room_list is not None else rooms(21.0, 20.8, 21.2),
        **kw,
    )
    return logic.decide(data, settings or logic.Settings())


# ----------------------------------------------------------------------
# Plan
# ----------------------------------------------------------------------


def test_parse_plan_and_current_slot():
    plan = logic.parse_plan(solution([0, 1, 2, 2], dhw=[0, 0, 1, 0]), "hp1")
    assert len(plan.slots) == 4
    assert plan.current(NOW).heating_mode == 0  # 10:00 slot
    assert plan.current(NOW + timedelta(minutes=10)).heating_mode == 1
    assert plan.dhw_charge_within(NOW, 1.0)
    assert not logic.parse_plan(solution([0, 0]), "hp1").dhw_charge_within(NOW, 3.0)


def test_parse_plan_rejects_other_device():
    with pytest.raises(ValueError):
        logic.parse_plan(solution([1, 1]), "other")


# ----------------------------------------------------------------------
# SG Ready target
# ----------------------------------------------------------------------


def test_mapping_of_the_modes():
    assert run([1] * 4).sg_target == 2
    assert run([2] * 4).sg_target == 3
    assert run([4] * 4).sg_target == 4
    assert run([0] * 4).sg_target == 1
    custom = logic.Settings(sg_by_mode={0: 1, 1: 2, 2: 2, 3: 3, 4: 4})
    assert run([2] * 4, settings=custom).sg_target == 2


def test_stale_or_missing_plan_falls_back_to_normal():
    d = run([0] * 4, generated=NOW - timedelta(minutes=50))
    assert d.sg_target == 2 and "50 min old" in d.reason and not d.eos_fresh
    empty = logic.decide(
        logic.ControlInput(now=NOW, plan=None, rooms=rooms(21.0)), logic.Settings()
    )
    assert empty.sg_target == 2 and empty.reason == "NORMAL: no EOS plan"


def test_not_heating_season_is_normal():
    assert run([0] * 4, heating_season=False).sg_target == 2


def test_a_fresh_plan_is_executed_even_with_a_room_below_its_limit():
    """EOS plans with the room margins; HA only reports a cold room (2026-11-02)."""
    d = run([0] * 4, rooms(21.0, 19.4, 21.2))
    assert d.sg_target == 1
    assert "note: below limit: r1 19.4 < 19.5" in d.reason
    assert d.cold_rooms == ["r1 19.4 < 19.5"]
    assert "note" not in run([0] * 4, rooms(21.0, 19.8, 21.2)).reason


def test_per_room_limits():
    office = logic.RoomState("office", 17.0, lower_c=16.5, upper_c=22.0)
    assert "note" not in run([0] * 4, rooms(21.0, 21.0) + [office]).reason
    office.lower_c = 19.5
    d = run([0] * 4, rooms(21.0, 21.0) + [office])
    assert d.sg_target == 1 and "office 17.0 < 19.5" in d.reason


def test_airing_rooms_are_not_too_cold():
    aired = rooms(21.0, 18.0, airing=False)
    aired[1].airing = True
    d = run([0] * 4, aired)
    assert d.sg_target == 1
    assert d.room_min_margin_k == pytest.approx(1.5)  # aired room left out of the margin


def test_humidity_is_a_note_and_too_few_rooms_block_reduction():
    humid = rooms(21.0, 21.0)
    humid[0].humidity_high = True
    d = run([0] * 4, humid)
    assert d.sg_target == 1 and "humidity warning" in d.reason
    settings = logic.Settings(min_valid_rooms=3)
    assert "only 2 room values" in run([0] * 4, rooms(21.0, 21.0), settings=settings).reason


def test_reduction_lock():
    locked = run([0] * 4, reduction_locked_until=NOW + timedelta(minutes=30))
    assert locked.sg_target == 2 and "locked" in locked.reason
    assert run([0] * 4, reduction_locked_until=NOW - timedelta(minutes=1)).sg_target == 1


def test_raising_above_the_warmest_room_limit_is_only_noted():
    d = run([2] * 4, rooms(21.0, 23.6))
    assert d.sg_target == 3 and "r1 23.6" in d.reason
    assert "note" not in run([2] * 4, rooms(21.0, 23.4)).reason


def test_zone_rooms_use_the_reduced_setpoint():
    upstairs = rooms(19.6, in_zone=True)
    downstairs = rooms(21.0)
    d = run([0] * 4, upstairs + downstairs, zone=[1] * 4, reduced_setpoint_c=19.0)
    assert d.sg_target == 1 and "note" not in d.reason  # zone limit 18.0
    outside = run([0] * 4, upstairs + downstairs, zone=[0] * 4, reduced_setpoint_c=19.0)
    assert outside.sg_target == 1 and "r0 19.6 < 19.5" not in outside.reason


# ----------------------------------------------------------------------
# Holiday
# ----------------------------------------------------------------------


def holiday(modes, temps=(17.5, 18.0), **kw):
    kw.setdefault("away", [1] * len(modes))
    return run(
        modes,
        rooms(*temps),
        holiday=True,
        holiday_return=kw.pop("ret", NOW + timedelta(days=2)),
        reduced_setpoint_c=18.0,
        **kw,
    )


def test_holiday_normal_maps_to_reduced_and_standby_follows_eos():
    d = holiday([0] * 4)
    assert d.standby and d.sg_target == 1 and not d.dhw_charge
    heat = holiday([1] * 4)
    assert not heat.standby and heat.sg_target == 1  # holiday temperature via reduced setpoint
    assert "EOS plans NORMAL" in heat.standby_reason


def test_holiday_ignores_a_plan_without_holiday():
    d = holiday([1] * 4, away=[0] * 4)
    assert d.standby and "without holiday" in d.standby_reason


def test_holiday_floor_and_restart():
    cold = holiday([0] * 4, temps=(15.8, 18.0))
    assert not cold.standby and "15.8" in cold.standby_reason
    missing = holiday([0] * 4, generated=NOW - timedelta(hours=2))
    assert missing.standby  # EOS missing: standby as reserve
    restart = holiday([0] * 4, generated=NOW - timedelta(hours=2), ret=NOW + timedelta(minutes=30))
    assert not restart.standby and restart.dhw_setpoints_restore


def test_holiday_hot_water_charge_restores_setpoints_first():
    soon = holiday([0] * 12, dhw=[0] * 8 + [1] * 4)
    assert soon.standby and soon.dhw_setpoints_restore and not soon.dhw_charge
    now = holiday([0] * 4, dhw=[1] * 4)
    assert not now.standby and now.dhw_charge


def test_holiday_standby_from_the_eos_column():
    """EOS states the standby itself: REDUCED near the floor is no standby."""
    d = holiday([0] * 4, standby=[1] * 4)
    assert d.standby and d.standby_reason == "standby: EOS plans standby"
    near_floor = holiday([0] * 4, standby=[0] * 4)
    assert not near_floor.standby and "EOS plans REDUCED" in near_floor.standby_reason
    # the room floor of the controller still wins over the plan
    cold = holiday([0] * 4, standby=[1] * 4, temps=(15.8, 18.0))
    assert not cold.standby
    # without the column (older EOS): derived from REDUCED without hot water
    assert holiday([0] * 4).standby_reason == "standby: EOS plans REDUCED without hot water"


def test_parse_plan_standby_column():
    plan = logic.parse_plan(solution([0, 0], standby=[1, 0]), "hp1")
    assert [s.standby for s in plan.slots] == [True, False]
    assert logic.parse_plan(solution([0]), "hp1").slots[0].standby is None


def test_hot_water_outside_holiday():
    assert run([1] * 4, dhw=[1] * 4).dhw_charge
    assert not run([1] * 4, dhw=[1] * 4, generated=NOW - timedelta(hours=1)).dhw_charge


# ----------------------------------------------------------------------
# Figures for EOS
# ----------------------------------------------------------------------


def test_room_figures():
    room_list = rooms(20.0, 21.0, 22.0)
    room_list[2].humidity_pct = 66.0
    room_list[0].has_windows = room_list[1].has_windows = True
    room_list[1].window_open = room_list[1].airing = True
    d = run([1] * 4, room_list)
    assert d.room_mean_c == pytest.approx(21.0)
    assert d.room_min_margin_k == pytest.approx(0.5)
    assert d.room_max_margin_k == pytest.approx(1.5)
    assert d.coldest_room == "r0" and d.warmest_room == "r2"
    assert d.window_open_share == pytest.approx(0.5)
    assert d.humidity_max_pct == 66.0
    attrs = d.as_attributes()
    assert attrs["eos_mode"] == "NORMAL" and attrs["room_mean_c"] == 21.0


def test_margins_use_the_limits_valid_now():
    """Holiday: margin against the holiday floor (standby down to it), not 19.5."""
    d = holiday([0] * 4, temps=(17.5, 18.0))
    assert d.room_min_margin_k == pytest.approx(1.5)  # 17.5 - 16.0
    # set-back zone: rooms in the zone against the reduced setpoint - 1
    zone_rooms = rooms(18.5, lower=19.5, in_zone=True) + rooms(21.0)
    z = run([1] * 4, zone_rooms, zone=[1] * 4, reduced_setpoint_c=19.0)
    assert z.room_min_margin_k == pytest.approx(0.5)  # 18.5 - 18.0
    no_zone = run([1] * 4, zone_rooms, zone=[0] * 4, reduced_setpoint_c=19.0)
    assert no_zone.room_min_margin_k == pytest.approx(-1.0)  # 18.5 - 19.5


def test_holiday_without_reduced_setpoint_uses_the_holiday_floor():
    d = run([0] * 4, rooms(16.5, 17.0), holiday=True, away=[1] * 4)
    assert d.sg_target == 1 and "note" not in d.reason  # floor 16, not the room limit 19.5
    cold = run([0] * 4, rooms(15.5, 17.0), holiday=True, away=[1] * 4)
    assert cold.sg_target == 1 and "r0 15.5 < 16.0" in cold.reason
    assert not cold.standby  # the frost floor still blocks the holiday standby


# ----------------------------------------------------------------------
# Settle: a changed decision is accepted only after it stayed the same
# ----------------------------------------------------------------------


def _decision(sg, standby=False, reason=None, standby_reason=""):
    return logic.Decision(
        sg_target=sg,
        reason=reason or f"SG {sg}",
        standby=standby,
        standby_reason=standby_reason,
    )


def test_settle_accepts_the_first_decision_at_once():
    settle = logic.Settle(seconds=10)
    decision, wait = settle.apply(_decision(1), NOW)
    assert decision.sg_target == 1 and wait is None and decision.pending is None


def test_settle_holds_a_change_for_the_settle_time():
    settle = logic.Settle(seconds=10)
    settle.apply(_decision(2), NOW)
    held, wait = settle.apply(_decision(1, reason="REDUCED -> SG 1"), NOW)
    assert held.sg_target == 2 and held.reason == "SG 2"
    assert held.pending == "REDUCED -> SG 1 (in 10 s)"
    assert wait == pytest.approx(10)
    held, wait = settle.apply(_decision(1), NOW + timedelta(seconds=6))
    assert held.sg_target == 2 and wait == pytest.approx(4)
    accepted, wait = settle.apply(_decision(1), NOW + timedelta(seconds=10))
    assert accepted.sg_target == 1 and accepted.pending is None and wait is None


def test_settle_restarts_when_the_change_flips_back_or_changes():
    settle = logic.Settle(seconds=10)
    settle.apply(_decision(2), NOW)
    settle.apply(_decision(1), NOW)
    # back to the accepted value: nothing pending any more
    back, wait = settle.apply(_decision(2), NOW + timedelta(seconds=5))
    assert back.sg_target == 2 and back.pending is None and wait is None
    settle.apply(_decision(1), NOW + timedelta(seconds=8))
    # another change restarts the time
    held, wait = settle.apply(_decision(3), NOW + timedelta(seconds=15))
    assert held.sg_target == 2 and wait == pytest.approx(10)
    accepted, _ = settle.apply(_decision(3), NOW + timedelta(seconds=25))
    assert accepted.sg_target == 3


def test_settle_holds_standby_and_names_its_reason():
    settle = logic.Settle(seconds=10)
    settle.apply(_decision(2, standby=True, standby_reason="standby: EOS plans standby"), NOW)
    held, _ = settle.apply(
        _decision(2, standby=False, standby_reason="no standby: EOS plans NORMAL"), NOW
    )
    assert held.standby is True
    assert held.standby_reason == "standby: EOS plans standby"
    assert held.pending == "no standby: EOS plans NORMAL (in 10 s)"


def test_settle_keeps_current_measurements_while_holding():
    settle = logic.Settle(seconds=10)
    settle.apply(_decision(2), NOW)
    new = _decision(1)
    new.room_mean_c = 20.4
    held, _ = settle.apply(new, NOW)
    assert held.sg_target == 2 and held.room_mean_c == 20.4


def test_settle_zero_accepts_every_change():
    settle = logic.Settle(seconds=0)
    settle.apply(_decision(2), NOW)
    decision, wait = settle.apply(_decision(1), NOW)
    assert decision.sg_target == 1 and wait is None


# ----------------------------------------------------------------------
# Heating zones (multi-zone EOS)
# ----------------------------------------------------------------------


def zone_solution(og, eg, house, generated=NOW - timedelta(minutes=5)):
    plan = solution(house, generated=generated)
    for (stamp, row), o, e in zip(sorted(plan["solution"]["data"].items()), og, eg):
        row["hp1_zone_og_heating_mode"] = float(o)
        row["hp1_zone_eg_heating_mode"] = float(e)
    return plan


def zone_rooms():
    return [
        logic.RoomState("Flur OG", 19.3, lower_c=19.5, upper_c=23.5, zone="og"),
        logic.RoomState("Bad OG", 19.8, lower_c=19.5, upper_c=23.5, zone="og"),
        logic.RoomState("Küche", 21.4, lower_c=19.5, upper_c=23.5, zone="eg"),
        logic.RoomState("Wohnzimmer", 21.0, lower_c=19.5, upper_c=23.5, zone="eg"),
        logic.RoomState("Garage", 15.0, lower_c=5.0, upper_c=30.0),
    ]


def test_parse_plan_reads_the_zone_modes():
    plan = logic.parse_plan(zone_solution([4, 4, 1, 1], [0, 0, 0, 1], [4, 4, 1, 1]), "hp1")
    assert plan.current(NOW).zone_modes == {"og": 4, "eg": 0}
    assert logic.parse_plan(solution([1, 1]), "hp1").current(NOW).zone_modes == {}


def test_zone_figures_and_modes():
    data = logic.ControlInput(
        now=NOW,
        plan=logic.parse_plan(zone_solution([4] * 4, [0] * 4, [4] * 4), "hp1"),
        rooms=zone_rooms(),
    )
    d = logic.decide(data, logic.Settings())
    assert set(d.zones) == {"og", "eg"}  # rooms without a zone are no zone
    og, eg = d.zones["og"], d.zones["eg"]
    assert og.mode == logic.FORCED and eg.mode == logic.REDUCED
    assert og.room_mean_c == pytest.approx(19.55)
    assert og.room_min_margin_k == pytest.approx(-0.2) and og.coldest_room == "Flur OG"
    assert eg.room_max_margin_k == pytest.approx(2.1)
    assert d.sg_target == 4
    assert d.as_attributes()["zones"]["og"]["mode"] == "FORCED"


def test_zones_fall_back_to_normal_without_a_plan():
    stale = logic.ControlInput(
        now=NOW,
        plan=logic.parse_plan(
            zone_solution([4] * 4, [0] * 4, [4] * 4, generated=NOW - timedelta(hours=2)), "hp1"
        ),
        rooms=zone_rooms(),
    )
    d = logic.decide(stale, logic.Settings())
    assert d.sg_target == 2
    assert {z.mode for z in d.zones.values()} == {logic.NORMAL}


def test_a_zone_missing_in_the_plan_follows_the_house_mode():
    data = logic.ControlInput(
        now=NOW, plan=logic.parse_plan(solution([3] * 4), "hp1"), rooms=zone_rooms()
    )
    assert logic.decide(data, logic.Settings()).zones["og"].mode == logic.PREHEAT


def test_zone_measurements_for_eos():
    from importlib import util

    path = LOGIC.parent / "measurements.py"
    spec = util.spec_from_file_location("eos_control_measurements", path)
    measurements = util.module_from_spec(spec)
    spec.loader.exec_module(measurements)
    data = logic.ControlInput(
        now=NOW,
        plan=logic.parse_plan(zone_solution([1] * 4, [1] * 4, [1] * 4), "hp1"),
        rooms=zone_rooms(),
    )
    zones = logic.decide(data, logic.Settings()).zones
    values = measurements.zone_values("hp1", zones)
    assert values["hp1-og-room-temperature"] == pytest.approx(19.55)
    assert values["hp1-og-room-min-margin"] == pytest.approx(-0.2)
    assert values["hp1-eg-room-max-margin"] == pytest.approx(2.1)
    keys = measurements.computed_keys("hp1", ["og"])
    assert "hp1-og-room-temperature" in keys and "hp1-room-temperature" in keys


# ----------------------------------------------------------------------
# Upstream EOS (OHMRAKEL42): modes derived from the planned heat
# ----------------------------------------------------------------------


def upstream_solution(heat, room, rod=None):
    """Solution as upstream EOS returns it: the thermal plan is in ``prediction``."""
    start = NOW.replace(minute=0)
    thermal, grid = {}, {}
    for i, (q, t) in enumerate(zip(heat, room)):
        stamp = (start + timedelta(minutes=15 * i)).isoformat()
        row = {"hp1_planned_heat_w": float(q), "hp1_room_temperature_c": float(t)}
        if rod is not None:
            row["rod_planned_heat_w"] = float(rod[i])
        thermal[stamp] = row
        grid[stamp] = {"grid_consumption_energy_wh": 100.0, "costs_amt": 0.03}
    return {
        "generated_at": NOW.isoformat(),
        "solution": {"data": grid},
        "prediction": {"data": thermal},
    }


def test_solution_rows_merge_both_frames():
    sol = upstream_solution([1000.0], [21.0])
    rows = logic.solution_rows(sol)
    (row,) = rows.values()
    assert row["hp1_planned_heat_w"] == 1000.0
    assert row["grid_consumption_energy_wh"] == 100.0


def test_modes_follow_the_planned_heat_and_room():
    heat = [0.0, 3000.0, 6000.0, 9500.0, 3000.0, 3000.0]
    room = [21.0, 21.0, 21.1, 21.3, 22.2, 21.9]
    modes = logic.derive_heating_modes(heat, room, target_c=21.0)
    assert modes == [
        logic.REDUCED,  # no heat
        logic.NORMAL,  # heat, room stays at the target
        logic.PREHEAT,  # room rises and ends 0.3 K above the target
        logic.FORCED,  # room rises and ends 1.2 K above the target: much heat stored
        logic.NORMAL,  # room falls: heat only slows the cooling
        logic.NORMAL,  # last slot: no end value, no storing known
    ]


def test_holding_a_room_above_the_target_is_no_preheat():
    """Evening of 19.12.2026: the plan holds 21.3 degC, then charges the floor at night."""
    hold = [2333.0] * 4
    hold_room = [21.25, 21.26, 21.28, 21.29, 21.30]
    charge = [10000.0] * 4
    charge_room = [21.21, 21.20, 21.21, 21.29, 21.37]
    modes = logic.derive_heating_modes(hold + charge, hold_room[:4] + charge_room, 21.0)
    assert modes[:4] == [logic.NORMAL] * 4  # rises by 0.01 K per slot at most: holding
    assert modes[4:6] == [logic.NORMAL, logic.NORMAL]  # not yet warming
    assert modes[6] == logic.PREHEAT  # 21.21 -> 21.29: stored above the target


def test_a_charge_of_the_screed_is_preheat_before_the_room_rises():
    """Night of 20.12.2026: 10 kW from 02:00, the room rises only an hour later."""
    heat = [3000.0, 3000.0, 10000.0, 10000.0, 10000.0, 5683.0, 0.0]
    room = [21.24, 21.24, 21.23, 21.23, 21.24, 21.25, 21.25]
    without = logic.derive_heating_modes(heat, room, 21.0)
    assert without[2:5] == [logic.NORMAL] * 3  # the room rule alone misses the charge
    modes = logic.derive_heating_modes(heat, room, 21.0, preheat_heat_w=6000.0)
    assert modes == [
        logic.NORMAL,  # 3 kW: the heating curve covers it
        logic.NORMAL,
        logic.PREHEAT,  # 10 kW: stored in the screed
        logic.PREHEAT,
        logic.PREHEAT,
        logic.NORMAL,  # 5.7 kW: below the threshold, the room does not rise
        logic.REDUCED,
    ]


def test_planned_heat_threshold_off_by_default_in_the_parser():
    sol = upstream_solution(heat=[10000.0, 10000.0], room=[21.0, 21.0])
    assert [s.heating_mode for s in logic.parse_plan(sol, "hp1").slots] == [logic.NORMAL] * 2
    plan = logic.parse_plan(sol, "hp1", preheat_heat_w=6000.0)
    assert [s.heating_mode for s in plan.slots] == [logic.PREHEAT] * 2


def test_upstream_plan_is_parsed_with_derived_modes_and_the_rod():
    sol = upstream_solution(
        heat=[0.0, 4000.0, 4000.0], room=[21.0, 21.0, 21.5], rod=[0.0, 3000.0, 50.0]
    )
    plan = logic.parse_plan(sol, "hp1", target_c=21.0, rod_device_id="rod")
    # rises from 21.0 to 21.5 in the second slot: stored; the last slot has no end value
    assert [s.heating_mode for s in plan.slots] == [logic.REDUCED, logic.PREHEAT, logic.NORMAL]
    assert [s.dhw_mode for s in plan.slots] == [0.0, 2.0, 0.0]
    # Without the rod source the hot water stays unplanned.
    plain = logic.parse_plan(sol, "hp1", target_c=21.0)
    assert all(s.dhw_mode is None for s in plain.slots)


def test_a_plan_without_the_device_is_still_an_error():
    with pytest.raises(ValueError, match="no heat pump"):
        logic.parse_plan(upstream_solution([0.0], [21.0]), "other")


# ----------------------------------------------------------------------
# Mode hold: a plan-driven SG change waits for the hold time
# ----------------------------------------------------------------------


def _plan_decision(sg, reason=None):
    decision = _decision(sg, reason=reason or f"PLAN -> SG {sg}")
    decision.plan_driven = True
    return decision


def test_mode_hold_keeps_a_plan_driven_change_for_the_hold_time():
    settle = logic.Settle(seconds=0, mode_hold_seconds=1800)
    settle.apply(_plan_decision(2, "NORMAL -> SG 2"), NOW)
    # the first change after a start is not held
    first, wait = settle.apply(_plan_decision(3, "PREHEAT -> SG 3"), NOW + timedelta(minutes=1))
    assert first.sg_target == 3 and wait is None
    # a replan flips back 10 min later: held
    held, wait = settle.apply(_plan_decision(2, "NORMAL -> SG 2"), NOW + timedelta(minutes=11))
    assert held.sg_target == 3 and held.reason == "PREHEAT -> SG 3"
    assert held.pending == "NORMAL -> SG 2 (mode hold, in 20 min)"
    assert wait == pytest.approx(1200)
    # the plan agrees again: nothing pending, the hold is not restarted
    same, wait = settle.apply(_plan_decision(3, "PREHEAT -> SG 3"), NOW + timedelta(minutes=15))
    assert same.sg_target == 3 and same.pending is None and wait is None
    # after the hold time the change goes through
    later, wait = settle.apply(_plan_decision(2, "NORMAL -> SG 2"), NOW + timedelta(minutes=31))
    assert later.sg_target == 2 and later.pending is None and wait is None


def test_mode_hold_does_not_hold_fallbacks_and_safety_rules():
    settle = logic.Settle(seconds=0, mode_hold_seconds=1800)
    settle.apply(_plan_decision(2), NOW)
    settle.apply(_plan_decision(3), NOW + timedelta(minutes=1))
    # plan too old: NORMAL at once
    fallback, wait = settle.apply(
        _decision(2, reason="NORMAL: EOS plan 50 min old"), NOW + timedelta(minutes=2)
    )
    assert fallback.sg_target == 2 and wait is None
    # back from a fallback to the plan: not held either
    back, wait = settle.apply(_plan_decision(1), NOW + timedelta(minutes=3))
    assert back.sg_target == 1 and wait is None


def test_mode_hold_zero_accepts_every_plan_change():
    settle = logic.Settle(seconds=0, mode_hold_seconds=0)
    settle.apply(_plan_decision(2), NOW)
    settle.apply(_plan_decision(3), NOW + timedelta(minutes=1))
    flipped, wait = settle.apply(_plan_decision(2), NOW + timedelta(minutes=2))
    assert flipped.sg_target == 2 and wait is None


def test_decide_marks_plan_driven_targets():
    assert run([logic.PREHEAT] * 4, rooms(21.0)).plan_driven
    assert not run([logic.PREHEAT] * 4, rooms(21.0), generated=NOW - timedelta(hours=2)).plan_driven
