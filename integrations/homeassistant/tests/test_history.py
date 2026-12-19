"""History from the recorder: accuracy, daily costs, outlook, lead memory (no HA)."""

from datetime import date, datetime, timedelta, timezone

import pytest
from custom_components.eos_control import charts, history

UTC = timezone.utc
H0 = datetime(2026, 12, 17, 0, 0, tzinfo=UTC)


def hours(values, start=H0):
    return {start + timedelta(hours=i): float(v) for i, v in enumerate(values)}


def test_accuracy_over_the_common_hours():
    predicted = hours([1.0, 2.0, 3.0, 9.0])
    actual = hours([1.5, 1.0, 3.0])  # the 4th hour has no actual value
    result = history.accuracy(predicted, actual)
    assert result == {"n": 3, "mae": 0.5, "bias": pytest.approx(0.167, abs=1e-3), "rmse": 0.645}
    assert history.accuracy(predicted, {}) is None


def test_lead_memory_keeps_the_forecast_issued_before_the_lead():
    memory = history.LeadMemory(lead_hours=6)
    slot = H0 + timedelta(hours=10)
    row = {"t": slot.isoformat(), "pv_wh": 100.0}
    assert memory.update([row], now=H0)  # 10 h ahead: taken
    newer = {"t": slot.isoformat(), "pv_wh": 900.0}
    assert memory.update([newer], now=H0 + timedelta(hours=3))  # 7 h ahead: still taken
    assert not memory.update(
        [{"t": slot.isoformat(), "pv_wh": 5.0}], now=H0 + timedelta(hours=5)
    )  # 5 h ahead: too late, the 7 h forecast stays
    assert memory.series()[0]["pv_wh"] == 900.0
    # restored from storage with the same lead
    again = history.LeadMemory.from_list(memory.as_list(), 6)
    assert again.series() == memory.series()


def test_lead_memory_without_lead_follows_the_newest_forecast_and_keeps_the_past():
    memory = history.LeadMemory(lead_hours=0)
    slot = H0 + timedelta(hours=1)
    memory.update([{"t": slot.isoformat(), "price_amt_kwh": 0.3}], now=H0)
    memory.update([{"t": slot.isoformat(), "price_amt_kwh": 0.4}], now=H0 + timedelta(minutes=30))
    # the slot has started: a later forecast no longer changes it
    memory.update([{"t": slot.isoformat(), "price_amt_kwh": 0.9}], now=slot + timedelta(minutes=5))
    assert memory.series()[0]["price_amt_kwh"] == 0.4
    # dropped after keep_hours
    memory.update([], now=slot + timedelta(hours=49))
    assert memory.series() == []


def test_daily_costs_realised_and_planned():
    day1 = [1.0] * 24  # 1 kWh import per hour
    series = {
        "sensor.import": hours(day1 + [5.0]),  # one hour of the running day
        "sensor.export": hours([0.5] * 24),
        "plan_import": hours([0.8] * 24),
        "plan_export": hours([0.5] * 24),
        "price": hours([0.30] * 25),
        "feed_in": hours([0.08] * 24),
    }
    rows = history.daily_costs(
        series,
        "sensor.import",
        "sensor.export",
        "plan_import",
        "plan_export",
        "price",
        "feed_in",
        UTC,
        today=date(2026, 12, 18),
    )
    assert rows == [
        {
            "date": "2026-12-17",
            "net_amt": round(24 * (0.30 - 0.5 * 0.08), 2),
            "hours": 24,
            "planned_net_amt": round(24 * (0.8 * 0.30 - 0.5 * 0.08), 2),
        }
    ]


def test_daily_costs_need_a_price():
    series = {"sensor.import": hours([1.0] * 3)}
    rows = history.daily_costs(
        series, "sensor.import", "", "p", "", "price", "feed_in", UTC, date(2027, 1, 1)
    )
    assert rows == []


def test_plan_outlook_against_plain_self_consumption():
    now = H0
    plan, forecast = [], []
    for i in range(4):
        t = (H0 + timedelta(minutes=15 * i)).isoformat()
        # battery covers the load: no import planned
        plan.append({"t": t, "load_wh": 500.0, "costs_amt": 0.0, "revenue_amt": 0.0})
        forecast.append({"t": t, "pv_wh": 100.0, "price_amt_kwh": 0.3, "feed_in_amt_kwh": 0.08})
    result = history.plan_outlook(plan, forecast, now)
    # baseline: 400 Wh from the grid per slot at 0.30 EUR/kWh
    assert result == {
        "hours": 24.0,
        "slots": 4,
        "planned_net_amt": 0.0,
        "baseline_net_amt": 0.48,
        "saving_amt": 0.48,
    }
    assert history.plan_outlook(plan, [], now) is None


def test_summary_and_hour_rows():
    now = H0 + timedelta(hours=3)
    pairs = [
        history.HistoryPair("pv", "eos_control:forecast_pv", "sensor.pv"),
        history.HistoryPair("plan_room", "eos_control:plan_hp1_room", "sensor.room", "level"),
    ]
    series = {
        "eos_control:forecast_pv": hours([1.0, 2.0, 3.0]),
        "sensor.pv": hours([1.0, 1.0, 1.0]),
        "eos_control:plan_hp1_room": hours([21.0]),
        "sensor.room": hours([20.5]),
    }
    summary = history.summarize(series, pairs, now=now, tz=UTC, days=30, lead_hours=6)
    assert summary["kpi"]["pv_mae"] == 1.0 and summary["kpi"]["pv_n"] == 3
    assert summary["kpi"]["plan_room_bias"] == 0.5
    assert summary["source"] == "recorder" and summary["forecast_lead_h"] == 6
    rows = history.hour_rows(series, pairs, now, hours=72)
    assert rows[0] == {
        "t": H0.isoformat(),
        "pv_predicted": 1.0,
        "pv_actual": 1.0,
        "plan_room_predicted": 21.0,
        "plan_room_actual": 20.5,
    }
    assert len(rows) == 3


def test_statistic_rows_take_change_of_meters_and_mean_of_the_rest():
    start = H0.timestamp()
    result = {
        "sensor.import": [{"start": start, "change": 1.5, "mean": None}],
        "eos_control:plan_grid_import": [{"start": start, "mean": 1.2}],
        "sensor.room": [{"start": start, "mean": 21.0}, {"start": start + 3600, "mean": None}],
    }
    series = history.statistic_rows(result, {"sensor.import": "energy", "sensor.room": "level"})
    assert series["sensor.import"] == {H0: 1.5}
    assert series["eos_control:plan_grid_import"] == {H0: 1.2}
    assert series["sensor.room"] == {H0: 21.0}


def test_planned_power_of_upstream_eos_becomes_energy_per_slot():
    rows = []
    for i in range(4):
        t = (H0 + timedelta(minutes=15 * i)).isoformat()
        rows.append(t)
    sol = {
        "solution": {"data": {t: {"load_energy_wh": 100.0} for t in rows}},
        "prediction": {
            "data": {
                t: {
                    "hp1_planned_electric_w": 2000.0,
                    "hp1_planned_heat_w": 8000.0,
                    "rod_planned_electric_w": 3000.0,
                }
                for t in rows
            }
        },
    }
    plan = charts.plan_rows(sol, "hp1", "rod")
    assert plan[0]["heat_pump_wh"] == 500.0  # 2 kW for 15 min
    assert plan[0]["heat_wh"] == 2000.0
    assert plan[0]["rod_wh"] == 750.0
    assert plan[0]["load_wh"] == 100.0
    assert not any(k.endswith("_w") for k in plan[0])
    assert plan[0]["heating_mode"] == 1  # heat without a room above the target: NORMAL
    hourly = charts.hourly(plan, UTC)
    assert hourly[0]["heat_pump_kwh"] == 2.0 and hourly[0]["rod_kwh"] == 3.0


def test_heating_mode_of_upstream_eos_is_derived_for_the_plan_rows():
    stamps = [(H0 + timedelta(minutes=15 * i)).isoformat() for i in range(3)]
    heat = [0.0, 4000.0, 4000.0]
    room = [21.0, 21.0, 22.5]
    sol = {
        "solution": {"data": {t: {"load_energy_wh": 100.0} for t in stamps}},
        "prediction": {
            "data": {
                t: {"hp1_planned_heat_w": q, "hp1_room_temperature_c": c}
                for t, q, c in zip(stamps, heat, room)
            }
        },
    }
    modes = [r["heating_mode"] for r in charts.plan_rows(sol, "hp1", target_c=21.0)]
    assert modes[0] == 0  # no heat: REDUCED
    assert modes[1] == 4  # room ends the slot 1.5 K above the target: FORCED
