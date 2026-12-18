"""Key figures of an optimization solution for people, and a comparison of two plans.

The solution of the optimization lists every column per slot. To judge a plan, or to
compare two plans (for example the plan of a second EOS during a shadow operation), a
few figures per horizon are enough:

- planned grid costs, revenue, import and export;
- energy of every heat source, how much of it falls into the cheapest slots, how often
  a source starts, and the planned temperatures against the comfort band;
- state of charge of the batteries.

The functions work on the JSON form of a solution (``GET
/v1/energy-management/optimization/solution``), so the plan of another EOS can be
summarised the same way. Upstream EOS puts the thermal plan into the ``prediction``
frame (``<id>_planned_electric_w``); earlier forks put an energy per slot into the
``solution`` frame (``<id>_energy_wh`` next to ``<id>_heating_mode``). Both are read.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Optional

from pydantic import Field

from akkudoktoreos.core.pydantic import PydanticBaseModel
from akkudoktoreos.utils.datetimeutil import DateTime, to_datetime

# A heat source "runs" in a slot from this electric power on.
RUNNING_POWER_W = 50.0
# Share of the slots of the horizon that count as cheap.
CHEAP_SLOT_SHARE = 1.0 / 3.0


class HeatSourceSummary(PydanticBaseModel):
    """Planned operation of one heat source within the horizon."""

    source_id: str = Field(json_schema_extra={"description": "Device id of the heat source."})
    electric_kwh: float = Field(json_schema_extra={"description": "Planned electric energy."})
    heat_kwh: Optional[float] = Field(
        default=None, json_schema_extra={"description": "Planned heat, if the plan has it."}
    )
    starts: int = Field(
        json_schema_extra={"description": "Slots in which the source starts to run."}
    )
    mean_price_amt_kwh: Optional[float] = Field(
        default=None,
        json_schema_extra={"description": "Electricity price weighted by the planned energy."},
    )
    cheap_share: Optional[float] = Field(
        default=None,
        json_schema_extra={
            "description": "Share of the planned energy in the cheapest third of the slots."
        },
    )
    temperature_min_c: Optional[float] = Field(
        default=None, json_schema_extra={"description": "Lowest planned temperature."}
    )
    temperature_max_c: Optional[float] = Field(
        default=None, json_schema_extra={"description": "Highest planned temperature."}
    )
    comfort_min_c: Optional[float] = Field(
        default=None, json_schema_extra={"description": "Lower end of the comfort band."}
    )
    comfort_max_c: Optional[float] = Field(
        default=None, json_schema_extra={"description": "Upper end of the comfort band."}
    )
    hours_outside_comfort: Optional[float] = Field(
        default=None,
        json_schema_extra={"description": "Hours with a planned temperature outside the band."},
    )


class BatterySummary(PydanticBaseModel):
    """Planned state of charge of one battery or vehicle within the horizon."""

    device_id: str = Field(json_schema_extra={"description": "Device id."})
    soc_start_pct: float = Field(json_schema_extra={"description": "At the start [%]."})
    soc_end_pct: float = Field(json_schema_extra={"description": "At the end [%]."})
    soc_min_pct: float = Field(json_schema_extra={"description": "Lowest [%]."})
    soc_max_pct: float = Field(json_schema_extra={"description": "Highest [%]."})


class PlanSummary(PydanticBaseModel):
    """Key figures of a plan within a horizon."""

    generated_at: Optional[str] = Field(
        default=None, json_schema_extra={"description": "Time the plan was made."}
    )
    start_datetime: str = Field(json_schema_extra={"description": "Start of the horizon."})
    end_datetime: str = Field(json_schema_extra={"description": "End of the horizon."})
    slots: int = Field(json_schema_extra={"description": "Slots of the plan in the horizon."})
    costs_amt: float = Field(json_schema_extra={"description": "Planned grid costs."})
    revenue_amt: float = Field(json_schema_extra={"description": "Planned feed-in revenue."})
    net_amt: float = Field(json_schema_extra={"description": "Costs minus revenue."})
    grid_import_kwh: float = Field(json_schema_extra={"description": "Planned grid import."})
    grid_export_kwh: float = Field(json_schema_extra={"description": "Planned grid export."})
    load_kwh: float = Field(json_schema_extra={"description": "Planned house load."})
    pv_kwh: float = Field(json_schema_extra={"description": "PV forecast."})
    base_load_kwh: float = Field(json_schema_extra={"description": "Load forecast."})
    mean_price_amt_kwh: Optional[float] = Field(
        default=None, json_schema_extra={"description": "Mean electricity price of the slots."}
    )
    heat_sources: list[HeatSourceSummary] = Field(
        default_factory=list, json_schema_extra={"description": "Planned heat sources."}
    )
    batteries: list[BatterySummary] = Field(
        default_factory=list, json_schema_extra={"description": "Planned batteries."}
    )


class PlanComparison(PydanticBaseModel):
    """Summary of this plan and, if configured, of the plan of another EOS."""

    hours: float = Field(json_schema_extra={"description": "Length of the horizon [h]."})
    plan: PlanSummary = Field(json_schema_extra={"description": "Plan of this EOS."})
    reference_url: Optional[str] = Field(
        default=None, json_schema_extra={"description": "EOS the plan is compared with."}
    )
    reference: Optional[PlanSummary] = Field(
        default=None, json_schema_extra={"description": "Plan of the other EOS."}
    )
    reference_error: Optional[str] = Field(
        default=None, json_schema_extra={"description": "Why the other plan is missing."}
    )
    notes: list[str] = Field(
        default_factory=list,
        json_schema_extra={"description": "Differences that make the figures hard to compare."},
    )


# ----------------------------------------------------------------------
# Reading a solution
# ----------------------------------------------------------------------


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def solution_rows(solution: Mapping[str, Any]) -> dict[DateTime, dict[str, Any]]:
    """Columns per slot from both frames of a solution in JSON form, ``solution`` wins."""
    rows: dict[DateTime, dict[str, Any]] = {}
    for part in ("prediction", "solution"):
        frame = solution.get(part)
        data = frame.get("data") if isinstance(frame, Mapping) else None
        if not isinstance(data, Mapping):
            continue
        for stamp, values in data.items():
            if not isinstance(values, Mapping):
                continue
            try:
                start = to_datetime(stamp)
            except (TypeError, ValueError):
                continue
            rows.setdefault(start, {}).update(values)
    return rows


def _slot_hours(starts: list[DateTime]) -> float:
    if len(starts) >= 2:
        seconds = (starts[1] - starts[0]).total_seconds()
        if seconds > 0:
            return seconds / 3600.0
    return 0.25


def heat_source_ids(columns: set[str]) -> dict[str, str]:
    """Heat source ids and how their energy is given: "power" (upstream) or "energy"."""
    sources: dict[str, str] = {}
    for column in columns:
        if column.endswith("_planned_electric_w"):
            sources[column[: -len("_planned_electric_w")]] = "power"
    for column in columns:
        if column.endswith("_heating_mode") and "_zone_" not in column:
            device = column[: -len("_heating_mode")]
            if f"{device}_energy_wh" in columns:
                sources.setdefault(device, "energy")
            if f"{device}_rod_energy_wh" in columns:
                sources.setdefault(f"{device}_rod", "rod")
    return sources


def _source_energy_wh(row: Mapping[str, Any], source: str, kind: str, hours: float) -> float:
    if kind == "power":
        return (_number(row.get(f"{source}_planned_electric_w")) or 0.0) * hours
    if kind == "rod":
        return _number(row.get(f"{source[: -len('_rod')]}_rod_energy_wh")) or 0.0
    return _number(row.get(f"{source}_energy_wh")) or 0.0


def _heat_source(
    source: str,
    kind: str,
    rows: list[dict[str, Any]],
    hours: float,
    cheap_price: Optional[float],
    comfort: Optional[tuple[float, float]],
) -> HeatSourceSummary:
    energies = [_source_energy_wh(row, source, kind, hours) for row in rows]
    prices = [_number(row.get("elec_price_amt_kwh")) for row in rows]
    total = sum(energies)
    running = [e >= RUNNING_POWER_W * hours for e in energies]
    starts = sum(1 for i, run in enumerate(running) if run and (i == 0 or not running[i - 1]))
    priced = [(e, p) for e, p in zip(energies, prices) if p is not None]
    mean_price = cheap_share = None
    if total > 0 and priced:
        priced_energy = sum(e for e, _ in priced)
        if priced_energy > 0:
            mean_price = sum(e * p for e, p in priced) / priced_energy
        if cheap_price is not None:
            cheap_share = sum(e for e, p in priced if p <= cheap_price) / total
    heat = None
    if kind == "power":
        heats = [_number(row.get(f"{source}_planned_heat_w")) for row in rows]
        if any(h is not None for h in heats):
            heat = sum((h or 0.0) * hours for h in heats) / 1000.0
    temperatures = [_number(row.get(f"{source}_room_temperature_c")) for row in rows]
    known = [t for t in temperatures if t is not None]
    outside = None
    if comfort is not None and known:
        lower, upper = comfort
        outside = sum(hours for t in known if t < lower - 0.05 or t > upper + 0.05)
    return HeatSourceSummary(
        source_id=source,
        electric_kwh=round(total / 1000.0, 2),
        heat_kwh=round(heat, 2) if heat is not None else None,
        starts=starts,
        mean_price_amt_kwh=round(mean_price, 4) if mean_price is not None else None,
        cheap_share=round(cheap_share, 3) if cheap_share is not None else None,
        temperature_min_c=round(min(known), 2) if known else None,
        temperature_max_c=round(max(known), 2) if known else None,
        comfort_min_c=comfort[0] if comfort else None,
        comfort_max_c=comfort[1] if comfort else None,
        hours_outside_comfort=round(outside, 2) if outside is not None else None,
    )


def _cheap_price(prices: list[float]) -> Optional[float]:
    if not prices:
        return None
    ordered = sorted(prices)
    index = max(0, math.ceil(len(ordered) * CHEAP_SLOT_SHARE) - 1)
    return ordered[index]


def summarize_plan(
    solution: Mapping[str, Any],
    start: DateTime,
    hours: float,
    comfort: Optional[Mapping[str, tuple[float, float]]] = None,
) -> PlanSummary:
    """Key figures of the slots of ``solution`` that start in ``[start, start + hours)``.

    Args:
        solution: Solution in JSON form (``/v1/energy-management/optimization/solution``).
        start: Start of the horizon.
        hours: Length of the horizon.
        comfort: Comfort band (lower, upper) per heat source id.

    Returns:
        The key figures; zero for a horizon without slots.
    """
    end = start.add(seconds=int(hours * 3600))
    by_start = solution_rows(solution)
    starts = sorted(t for t in by_start if start <= t < end)
    rows = [by_start[t] for t in starts]
    slot_hours = _slot_hours(sorted(by_start))

    def total(column: str) -> float:
        return sum(_number(row.get(column)) or 0.0 for row in rows)

    prices = [p for row in rows if (p := _number(row.get("elec_price_amt_kwh"))) is not None]
    cheap = _cheap_price(prices)
    columns = {column for row in rows for column in row}
    bands = comfort or {}
    sources = [
        _heat_source(source, kind, rows, slot_hours, cheap, bands.get(source))
        for source, kind in sorted(heat_source_ids(columns).items())
    ]
    batteries = []
    for column in sorted(c for c in columns if c.endswith("_soc_factor")):
        values = [v * 100.0 for row in rows if (v := _number(row.get(column))) is not None]
        if values:
            batteries.append(
                BatterySummary(
                    device_id=column[: -len("_soc_factor")],
                    soc_start_pct=round(values[0], 1),
                    soc_end_pct=round(values[-1], 1),
                    soc_min_pct=round(min(values), 1),
                    soc_max_pct=round(max(values), 1),
                )
            )
    costs, revenue = total("costs_amt"), total("revenue_amt")
    generated = solution.get("generated_at")
    return PlanSummary(
        generated_at=str(generated) if generated is not None else None,
        start_datetime=start.isoformat(),
        end_datetime=end.isoformat(),
        slots=len(rows),
        costs_amt=round(costs, 2),
        revenue_amt=round(revenue, 2),
        net_amt=round(costs - revenue, 2),
        grid_import_kwh=round(total("grid_consumption_energy_wh") / 1000.0, 2),
        grid_export_kwh=round(total("grid_feedin_energy_wh") / 1000.0, 2),
        load_kwh=round(total("load_energy_wh") / 1000.0, 2),
        pv_kwh=round(total("pvforecast_ac_energy_wh") / 1000.0, 2),
        base_load_kwh=round(total("loadforecast_energy_wh") / 1000.0, 2),
        mean_price_amt_kwh=round(sum(prices) / len(prices), 4) if prices else None,
        heat_sources=sources,
        batteries=batteries,
    )


def comparison_notes(plan: PlanSummary, reference: PlanSummary) -> list[str]:
    """Differences between two plans that make their figures hard to compare."""
    notes = []
    own = {s.source_id: s for s in plan.heat_sources if s.electric_kwh > 0}
    other = {s.source_id: s for s in reference.heat_sources if s.electric_kwh > 0}
    for source in sorted(set(other) - set(own)):
        notes.append(
            f"Heat source {source} uses {other[source].electric_kwh} kWh in the other plan "
            "but nothing in this one."
        )
    for source in sorted(set(own) - set(other)):
        notes.append(
            f"Heat source {source} uses {own[source].electric_kwh} kWh in this plan "
            "but nothing in the other one."
        )
    if plan.slots != reference.slots:
        notes.append(f"The plans cover {plan.slots} and {reference.slots} slots of the horizon.")
    for name, mine, theirs in (
        ("load forecast", plan.base_load_kwh, reference.base_load_kwh),
        ("PV forecast", plan.pv_kwh, reference.pv_kwh),
    ):
        if max(mine, theirs) > 0 and abs(mine - theirs) > 0.1 * max(mine, theirs):
            notes.append(
                f"The {name} differs ({mine} kWh against {theirs} kWh); "
                "the costs are not only a matter of the optimizer."
            )
    return notes


def horizon_start(now: DateTime, minutes: int = 15) -> DateTime:
    """Start of the slot of ``minutes`` that contains ``now``."""
    floored = now.replace(second=0, microsecond=0)
    return floored.subtract(minutes=floored.minute % minutes)
