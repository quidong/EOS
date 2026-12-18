"""History of forecasts, plans and actuals from the Home Assistant recorder (no HA imports).

The earlier fork kept a TimescaleDB with every run. Upstream EOS keeps nothing long-term,
so EOS Control writes what it needs as long-term statistics into the recorder instead:

- the plan of every completed hour (``eos_control:plan_*``, last plan that held the hour);
- the forecasts as issued ``lead`` hours before the hour (``eos_control:forecast_pv``,
  ``forecast_load``) and the prices (``forecast_price_import``, ``forecast_price_export``).

The meters and sensors of the house are in the recorder anyway. This module compares
the two per hour (accuracy of forecast and plan), adds up the grid costs per day and
the planned saving against plain self-consumption.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Iterable, Mapping, Optional

from .charts import parse_time

Series = dict[datetime, float]
"""Hourly values by start of the hour (aware datetime)."""


@dataclass(frozen=True)
class HistoryPair:
    """A forecast or plan series and the actual series it is judged against."""

    name: str
    predicted: str
    """Statistic id of the forecast or plan (``eos_control:...``)."""
    actual: str
    """Entity id (or statistic id) of the actual value in the recorder."""
    kind: str = "energy"
    """energy: kWh per hour (change of a meter); level: mean of the hour (temperature)."""


@dataclass
class LeadMemory:
    """Slot rows of a forecast as it was known ``lead_hours`` before the slot.

    A slot takes the values of a new forecast only while it starts at least
    ``lead_hours`` after now; later forecasts no longer change it. With ``lead_hours``
    0 every future slot follows the newest forecast and passed slots keep the last one.
    """

    lead_hours: float = 0.0
    keep_hours: float = 48.0
    rows: dict[str, dict] = field(default_factory=dict)

    def update(self, new_rows: Iterable[dict], now: datetime) -> bool:
        changed = False
        limit = now + timedelta(hours=self.lead_hours)
        for row in new_rows:
            start = parse_time(row.get("t"))
            if start is None or start < limit:
                continue
            key = start.isoformat()
            if self.rows.get(key) != row:
                self.rows[key] = row
                changed = True
        cutoff = now - timedelta(hours=self.keep_hours)
        kept = {t: r for t, r in self.rows.items() if (s := parse_time(t)) and s >= cutoff}
        changed = changed or len(kept) != len(self.rows)
        self.rows = kept
        return changed

    def series(self) -> list[dict]:
        items = [(parse_time(t), r) for t, r in self.rows.items()]
        return [r for s, r in sorted((i for i in items if i[0] is not None), key=lambda i: i[0])]

    def as_list(self) -> list[dict]:
        return self.series()

    @classmethod
    def from_list(cls, data: Optional[list[Any]], lead_hours: float) -> "LeadMemory":
        memory = cls(lead_hours=lead_hours)
        for row in data or []:
            if isinstance(row, dict) and (start := parse_time(row.get("t"))) is not None:
                memory.rows[start.isoformat()] = row
        return memory


# ----------------------------------------------------------------------
# Comparison
# ----------------------------------------------------------------------


def accuracy(predicted: Series, actual: Series) -> Optional[dict[str, float]]:
    """Mean absolute error, bias (predicted - actual) and RMSE over the common hours."""
    hours = sorted(set(predicted) & set(actual))
    if not hours:
        return None
    errors = [predicted[h] - actual[h] for h in hours]
    n = len(errors)
    return {
        "n": n,
        "mae": round(sum(abs(e) for e in errors) / n, 3),
        "bias": round(sum(errors) / n, 3),
        "rmse": round(math.sqrt(sum(e * e for e in errors) / n), 3),
    }


def _cost(import_kwh: Series, export_kwh: Series, price: Series, feed_in: Series) -> dict:
    """Net grid costs per hour where import and price are known (export optional)."""
    result = {}
    for hour, value in import_kwh.items():
        if hour not in price:
            continue
        amount = value * price[hour]
        if hour in export_kwh and hour in feed_in:
            amount -= export_kwh[hour] * feed_in[hour]
        result[hour] = amount
    return result


def _per_day(values: Series, tz: tzinfo) -> dict[date, tuple[float, int]]:
    days: dict[date, tuple[float, int]] = {}
    for hour, value in values.items():
        day = hour.astimezone(tz).date()
        total, count = days.get(day, (0.0, 0))
        days[day] = (total + value, count + 1)
    return days


def daily_costs(
    series: Mapping[str, Series],
    actual_import: str,
    actual_export: str,
    plan_import: str,
    plan_export: str,
    price: str,
    feed_in: str,
    tz: tzinfo,
    today: date,
) -> list[dict[str, Any]]:
    """Realised and planned net grid costs per completed day (oldest first)."""
    empty: Series = {}
    prices = series.get(price, empty)
    tariffs = series.get(feed_in, empty)
    actual = _per_day(
        _cost(series.get(actual_import, empty), series.get(actual_export, empty), prices, tariffs),
        tz,
    )
    planned = _per_day(
        _cost(series.get(plan_import, empty), series.get(plan_export, empty), prices, tariffs),
        tz,
    )
    rows = []
    for day in sorted(set(actual) | set(planned)):
        if day >= today:
            continue
        row: dict[str, Any] = {"date": day.isoformat()}
        if day in actual:
            row["net_amt"] = round(actual[day][0], 2)
            row["hours"] = actual[day][1]
        if day in planned:
            row["planned_net_amt"] = round(planned[day][0], 2)
        rows.append(row)
    return rows


def plan_outlook(
    plan: Iterable[dict], forecast: Iterable[dict], now: datetime, hours: float = 24.0
) -> Optional[dict[str, Any]]:
    """Planned net costs of the next ``hours`` and the same hours with plain self-consumption.

    The baseline keeps the planned house load (heat pump included) but has no battery and
    no shifting: PV covers the load, the rest comes from or goes to the grid.
    """
    end = now + timedelta(hours=hours)
    forecast_by_t = {r.get("t"): r for r in forecast}
    planned = baseline = 0.0
    slots = 0
    for row in plan:
        start = parse_time(row.get("t"))
        if start is None or start < now or start >= end:
            continue
        cost, revenue = row.get("costs_amt"), row.get("revenue_amt")
        fc = forecast_by_t.get(row.get("t"), {})
        price, tariff = fc.get("price_amt_kwh"), fc.get("feed_in_amt_kwh")
        load, pv = row.get("load_wh"), fc.get("pv_wh")
        if not all(isinstance(v, (int, float)) for v in (cost, price, load, pv)):
            continue
        planned += float(cost) - float(revenue or 0.0)
        surplus = float(pv) - float(load)
        baseline += max(-surplus, 0.0) / 1000.0 * float(price)
        baseline -= max(surplus, 0.0) / 1000.0 * float(tariff or 0.0)
        slots += 1
    if not slots:
        return None
    return {
        "hours": hours,
        "slots": slots,
        "planned_net_amt": round(planned, 2),
        "baseline_net_amt": round(baseline, 2),
        "saving_amt": round(baseline - planned, 2),
    }


def summarize(
    series: Mapping[str, Series],
    pairs: Iterable[HistoryPair],
    *,
    now: datetime,
    tz: tzinfo,
    days: int,
    lead_hours: float,
    costs: Optional[list[dict[str, Any]]] = None,
    outlook: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Key figures for the history sensor (same attribute names as the earlier fork)."""
    kpi: dict[str, Any] = {}
    since = now - timedelta(days=days)
    for pair in pairs:
        predicted = {h: v for h, v in series.get(pair.predicted, {}).items() if h >= since}
        result = accuracy(predicted, series.get(pair.actual, {}))
        if result is None:
            continue
        for key, value in result.items():
            kpi[f"{pair.name}_{key}"] = value
    return {
        "state": now.isoformat(),
        "enabled": True,
        "source": "recorder",
        "days_window": days,
        "forecast_lead_h": lead_hours,
        "kpi": kpi,
        "plan": outlook,
        "days": costs or [],
        "last_error": None,
    }


def hour_rows(
    series: Mapping[str, Series],
    pairs: Iterable[HistoryPair],
    now: datetime,
    hours: int = 72,
) -> list[dict[str, Any]]:
    """Per hour of the last ``hours``: ``<name>_actual`` and ``<name>_predicted``."""
    start = now - timedelta(hours=hours)
    rows: dict[datetime, dict[str, Any]] = {}
    for pair in pairs:
        for suffix, sid in (("predicted", pair.predicted), ("actual", pair.actual)):
            for hour, value in series.get(sid, {}).items():
                if start <= hour < now:
                    rows.setdefault(hour, {"t": hour.isoformat()})[f"{pair.name}_{suffix}"] = round(
                        value, 3
                    )
    return [rows[h] for h in sorted(rows)]


def statistic_rows(
    result: Mapping[str, Iterable[Mapping[str, Any]]],
    kinds: Mapping[str, str],
) -> dict[str, Series]:
    """Hourly series from ``statistics_during_period`` (``change`` or ``mean`` per id).

    ``kinds`` maps the statistic id to "energy" (change of a meter) or anything else
    (mean). External statistics of EOS Control are means; their ids are passed as
    "level" even for energies.
    """
    series: dict[str, Series] = {}
    for sid, rows in result.items():
        key = "change" if kinds.get(sid) == "energy" else "mean"
        values: Series = {}
        for row in rows:
            start = row.get("start")
            if isinstance(start, (int, float)):
                start = datetime.fromtimestamp(start, tz=timezone.utc)
            elif isinstance(start, str):
                start = parse_time(start)
            value = row.get(key)
            if isinstance(start, datetime) and isinstance(value, (int, float)):
                if value == value:  # NaN
                    values[start] = float(value)
        series[sid] = values
    return series
