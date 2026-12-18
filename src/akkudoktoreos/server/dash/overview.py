"""EOSdash Overview: key figures of the plan and its course, like a home dashboard.

The page shows the summary of ``/v1/energy-management/plan/summary`` (next to the plan of
another EOS if ``server.plan_comparison_url`` is set) and four charts of the current plan:
energy per hour with PV and price, planned temperatures against the comfort band with the
measured values of the last day, the planned power of the heat sources and the state of
charge of the batteries.
"""

from typing import Any, Optional, Union

import pandas as pd
import requests
from bokeh.models import ColumnDataSource, LinearAxis, Range1d
from fasthtml.common import Table, Tbody, Td, Th, Thead, Tr
from monsterui.franken import FT, H4, Card, Div, Grid, Li, P, Ul

from akkudoktoreos.optimization.plansummary import heat_source_ids, solution_rows
from akkudoktoreos.server.dash.bokeh import (
    Bokeh,
    bokey_apply_theme_to_plot,
    create_figure,
)
from akkudoktoreos.server.dash.components import Error
from akkudoktoreos.utils.datetimeutil import to_datetime

# Colors of the series, fixed so every chart uses the same one for the same thing.
COLOR_BASE_LOAD = "#5b8def"
COLOR_PV = "#f2c94c"
COLOR_GRID = "#e5484d"
COLOR_PRICE = "#a855f7"
COLOR_BAND = "#2e9e6b"
SOURCE_COLORS = ("#f97316", "#14b8a6", "#ec4899", "#84cc16", "#0ea5e9")
HOUR_MS = 3600 * 1000


def _source(frame: pd.DataFrame) -> ColumnDataSource:
    """Bokeh source from the columns of a frame (no index handling inside Bokeh)."""
    return ColumnDataSource(data={str(c): frame[c].tolist() for c in frame.columns})


def _series_source(series: pd.Series) -> ColumnDataSource:
    """Bokeh source with the columns "t" (time) and "v" (value) of a series."""
    return ColumnDataSource(data={"t": series.index.tolist(), "v": series.tolist()})


def _get(server: str, path: str, **params: Any) -> Any:
    response = requests.get(f"{server}{path}", params=params or None, timeout=30)
    response.raise_for_status()
    return response.json()


def _fmt(value: Any, unit: str = "", digits: int = 2) -> str:
    if value is None:
        return "–"
    if isinstance(value, float):
        return f"{value:.{digits}f}{unit}"
    return f"{value}{unit}"


def _diff(own: Any, other: Any, lower_is_better: Optional[bool]) -> FT:
    if not isinstance(own, (int, float)) or not isinstance(other, (int, float)):
        return Td("")
    delta = own - other
    if abs(delta) < 0.005:
        return Td("±0")
    style = ""
    if lower_is_better is not None:
        better = delta < 0 if lower_is_better else delta > 0
        style = "color: #2e9e6b" if better else "color: #e5484d"
    return Td(f"{delta:+.2f}", style=style)


def _row(label: str, own: Any, other: Any, unit: str, lower: Optional[bool], has_ref: bool) -> FT:
    cells = [Td(label), Td(_fmt(own, unit))]
    if has_ref:
        cells += [Td(_fmt(other, unit)), _diff(own, other, lower)]
    return Tr(*cells)


def SummaryCard(summary: dict, tz: str) -> FT:
    """Key figures of this plan and of the reference plan side by side."""
    plan = summary["plan"]
    reference = summary.get("reference")
    has_ref = reference is not None
    ref = reference or {}
    rows = [
        _row("Net grid costs", plan["net_amt"], ref.get("net_amt"), " €", True, has_ref),
        _row(
            "Grid import",
            plan["grid_import_kwh"],
            ref.get("grid_import_kwh"),
            " kWh",
            True,
            has_ref,
        ),
        _row(
            "Grid export",
            plan["grid_export_kwh"],
            ref.get("grid_export_kwh"),
            " kWh",
            None,
            has_ref,
        ),
        _row("House load", plan["load_kwh"], ref.get("load_kwh"), " kWh", None, has_ref),
        _row(
            "Load forecast", plan["base_load_kwh"], ref.get("base_load_kwh"), " kWh", None, has_ref
        ),
        _row("PV forecast", plan["pv_kwh"], ref.get("pv_kwh"), " kWh", None, has_ref),
    ]
    sources = {s["source_id"] for s in plan["heat_sources"]} | {
        s["source_id"] for s in ref.get("heat_sources", [])
    }
    own_sources = {s["source_id"]: s for s in plan["heat_sources"]}
    ref_sources = {s["source_id"]: s for s in ref.get("heat_sources", [])}
    for source in sorted(sources):
        mine, theirs = own_sources.get(source, {}), ref_sources.get(source, {})
        rows += [
            _row(
                f"{source}: energy",
                mine.get("electric_kwh"),
                theirs.get("electric_kwh"),
                " kWh",
                None,
                has_ref,
            ),
            _row(
                f"{source}: in cheap hours",
                _pct(mine.get("cheap_share")),
                _pct(theirs.get("cheap_share")),
                " %",
                False,
                has_ref,
            ),
            _row(
                f"{source}: price paid",
                mine.get("mean_price_amt_kwh"),
                theirs.get("mean_price_amt_kwh"),
                " €/kWh",
                True,
                has_ref,
            ),
            _row(f"{source}: starts", mine.get("starts"), theirs.get("starts"), "", True, has_ref),
            _row(
                f"{source}: lowest temperature",
                mine.get("temperature_min_c"),
                theirs.get("temperature_min_c"),
                " °C",
                None,
                has_ref,
            ),
            _row(
                f"{source}: highest temperature",
                mine.get("temperature_max_c"),
                theirs.get("temperature_max_c"),
                " °C",
                None,
                has_ref,
            ),
            _row(
                f"{source}: hours outside comfort",
                mine.get("hours_outside_comfort"),
                theirs.get("hours_outside_comfort"),
                " h",
                True,
                has_ref,
            ),
        ]
    own_batteries = {b["device_id"]: b for b in plan["batteries"]}
    ref_batteries = {b["device_id"]: b for b in ref.get("batteries", [])}
    for device in sorted(set(own_batteries) | set(ref_batteries)):
        mine, theirs = own_batteries.get(device, {}), ref_batteries.get(device, {})
        rows.append(
            _row(
                f"{device}: state of charge at the end",
                mine.get("soc_end_pct"),
                theirs.get("soc_end_pct"),
                " %",
                None,
                has_ref,
            )
        )
    head = [Th(""), Th("This EOS")]
    if has_ref:
        head += [Th("Reference"), Th("Difference")]
    parts: list[Any] = [
        P(
            f"Next {summary['hours']:g} h from {_local(plan['start_datetime'], tz)}. "
            f"Plan of this EOS from {_local(plan.get('generated_at'), tz)}"
            + (f", reference plan from {_local(ref.get('generated_at'), tz)}." if has_ref else "."),
            cls="text-sm",
        ),
        Table(Thead(Tr(*head)), Tbody(*rows), cls="uk-table uk-table-small uk-table-divider"),
    ]
    if summary.get("reference_error"):
        parts.append(Error(f"Reference plan not available: {summary['reference_error']}"))
    if summary.get("notes"):
        parts.append(Ul(*[Li(note) for note in summary["notes"]], cls="uk-list uk-list-bullet"))
    parts.append(
        P(
            "Green: better in this plan. Cheap hours are the cheapest third of the slots. "
            "A planned plan is compared, not what happened.",
            cls="text-xs",
        )
    )
    return Card(*parts, header=H4("Plan key figures"))


def _pct(value: Any) -> Optional[float]:
    return value * 100.0 if isinstance(value, (int, float)) else None


def _local(value: Any, tz: str) -> str:
    if not value:
        return "–"
    try:
        return to_datetime(value, in_timezone=tz).format("ddd HH:mm")
    except (TypeError, ValueError):
        return str(value)


def plan_frame(solution: dict, tz: str) -> pd.DataFrame:
    """Merged plan columns per slot with a naive local time index (for Bokeh)."""
    rows = solution_rows(solution)
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame.from_dict(
        {pd.Timestamp(t.isoformat()): v for t, v in rows.items()}, orient="index"
    ).sort_index()
    frame.index = pd.DatetimeIndex(frame.index).tz_convert(tz).tz_localize(None)
    return frame.apply(pd.to_numeric, errors="coerce")


def EnergyChart(frame: pd.DataFrame, sources: dict[str, str], dark: bool) -> FT:
    """Energy per hour: house load split into base load and heat sources, PV, grid, price."""
    hours = frame.index.to_series().diff().dt.total_seconds().median() / 3600.0
    hourly = pd.DataFrame(index=frame.index)
    source_cols = []
    for source, kind in sources.items():
        if kind == "power":
            values = frame.get(f"{source}_planned_electric_w", 0.0) * hours / 1000.0
        elif kind == "rod":
            values = frame.get(f"{source[: -len('_rod')]}_rod_energy_wh", 0.0) / 1000.0
        else:
            values = frame.get(f"{source}_energy_wh", 0.0) / 1000.0
        hourly[source] = values
        source_cols.append(source)
    load = frame.get("load_energy_wh", pd.Series(0.0, index=frame.index)) / 1000.0
    hourly["base load"] = (load - hourly[source_cols].sum(axis=1)).clip(lower=0.0)
    hourly["pv"] = frame.get("pvforecast_ac_energy_wh", 0.0) / 1000.0
    hourly["grid"] = frame.get("grid_consumption_energy_wh", 0.0) / 1000.0
    price = frame.get("elec_price_amt_kwh")
    data = hourly.fillna(0.0).resample("1h").sum()
    if price is not None:
        data["price"] = price.resample("1h").mean()
    data.index.name = "date_time"
    chart_data = _source(data.reset_index())
    stack = ["base load", *source_cols]
    colors = [COLOR_BASE_LOAD, *SOURCE_COLORS[: len(source_cols)]]
    plot = create_figure(
        x_axis_type="datetime",
        title="Planned energy per hour",
        y_axis_label="kWh",
        sizing_mode="stretch_width",
        height=360,
    )
    plot.vbar_stack(
        stack,
        x="date_time",
        width=HOUR_MS * 0.8,
        color=colors,
        source=chart_data,
        legend_label=stack,
    )
    plot.line("date_time", "pv", source=chart_data, color=COLOR_PV, line_width=3, legend_label="PV")
    plot.step(
        "date_time",
        "grid",
        source=chart_data,
        color=COLOR_GRID,
        line_width=2,
        mode="center",
        legend_label="grid import",
    )
    if "price" in data:
        prices = data["price"].dropna()
        if not prices.empty:
            plot.extra_y_ranges = {
                "price": Range1d(start=float(prices.min()) * 0.9, end=float(prices.max()) * 1.1)
            }
            plot.add_layout(LinearAxis(y_range_name="price", axis_label="€/kWh"), "right")
            plot.step(
                "date_time",
                "price",
                source=chart_data,
                color=COLOR_PRICE,
                line_width=2,
                line_dash="dashed",
                mode="center",
                y_range_name="price",
                legend_label="price",
            )
    plot.legend.location = "top_left"
    plot.legend.click_policy = "hide"
    plot.toolbar.autohide = True
    bokey_apply_theme_to_plot(plot, dark)
    return Bokeh(plot)


def TemperatureChart(
    frame: pd.DataFrame,
    sources: dict[str, str],
    bands: dict[str, tuple[float, float]],
    measured: dict[str, pd.Series],
    dark: bool,
) -> Optional[FT]:
    """Planned temperature per heat source with its comfort band and the measured values."""
    columns = [s for s in sources if f"{s}_room_temperature_c" in frame]
    if not columns:
        return None
    plot = create_figure(
        x_axis_type="datetime",
        title="Planned temperature (line), comfort band (area), measured (dots)",
        y_axis_label="°C",
        sizing_mode="stretch_width",
        height=360,
    )
    for index, source in enumerate(columns):
        color = SOURCE_COLORS[index % len(SOURCE_COLORS)]
        series = frame[f"{source}_room_temperature_c"].dropna()
        data = pd.DataFrame({"t": series.index, "c": series.values})
        if source in bands:
            data["low"], data["high"] = bands[source]
            plot.varea(
                "t",
                "low",
                "high",
                source=_source(data),
                fill_color=COLOR_BAND,
                fill_alpha=0.12,
                legend_label=f"{source} comfort",
            )
        plot.line(
            "t", "c", source=_source(data), color=color, line_width=3, legend_label=f"{source} plan"
        )
        if source in measured and not measured[source].empty:
            past = measured[source]
            plot.scatter(
                "t",
                "v",
                source=_series_source(past),
                color=color,
                size=4,
                alpha=0.7,
                legend_label=f"{source} measured",
            )
    plot.legend.location = "top_left"
    plot.legend.click_policy = "hide"
    plot.toolbar.autohide = True
    bokey_apply_theme_to_plot(plot, dark)
    return Bokeh(plot)


def HeatPowerChart(frame: pd.DataFrame, sources: dict[str, str], dark: bool) -> Optional[FT]:
    """Planned heat and electric power of the heat sources (upstream thermal plan)."""
    columns = [s for s, kind in sources.items() if kind == "power"]
    if not columns:
        return None
    plot = create_figure(
        x_axis_type="datetime",
        title="Planned power of the heat sources (heat solid, electric dashed)",
        y_axis_label="kW",
        sizing_mode="stretch_width",
        height=300,
    )
    for index, source in enumerate(columns):
        color = SOURCE_COLORS[index % len(SOURCE_COLORS)]
        for column, dash, label in (
            (f"{source}_planned_heat_w", "solid", "heat"),
            (f"{source}_planned_electric_w", "dashed", "electric"),
        ):
            if column in frame:
                series = frame[column].fillna(0.0) / 1000.0
                plot.step(
                    "t",
                    "v",
                    source=_series_source(series),
                    color=color,
                    line_dash=dash,
                    line_width=2,
                    mode="after",
                    legend_label=f"{source} {label}",
                )
    plot.legend.location = "top_left"
    plot.legend.click_policy = "hide"
    plot.toolbar.autohide = True
    bokey_apply_theme_to_plot(plot, dark)
    return Bokeh(plot)


def BatteryChart(frame: pd.DataFrame, dark: bool) -> Optional[FT]:
    """Planned state of charge of every battery and vehicle."""
    columns = [c for c in frame.columns if c.endswith("_soc_factor")]
    if not columns:
        return None
    plot = create_figure(
        x_axis_type="datetime",
        title="Planned state of charge",
        y_axis_label="%",
        y_range=Range1d(start=0, end=100),
        sizing_mode="stretch_width",
        height=260,
    )
    for index, column in enumerate(columns):
        series = frame[column].dropna() * 100.0
        plot.line(
            "t",
            "v",
            source=_series_source(series),
            line_width=3,
            color=SOURCE_COLORS[(index + 2) % len(SOURCE_COLORS)],
            legend_label=column[: -len("_soc_factor")],
        )
    plot.legend.location = "top_left"
    plot.toolbar.autohide = True
    bokey_apply_theme_to_plot(plot, dark)
    return Bokeh(plot)


def _measured(server: str, config: dict, tz: str) -> dict[str, pd.Series]:
    """Measured temperatures of the last day per heat source (zone room key)."""
    result: dict[str, pd.Series] = {}
    zones = (config.get("thermal") or {}).get("zones") or {}
    sources = (config.get("devices") or {}).get("heat_sources") or {}
    start = to_datetime().subtract(hours=24).isoformat()
    for source_id, source in sources.items():
        zone_ids = (source or {}).get("zone_ids") or []
        zone = zones.get(zone_ids[0]) if zone_ids else None
        key = (zone or {}).get("room_temperature_measurement_key")
        if not key:
            continue
        try:
            data = _get(
                server,
                "/v1/measurement/series",
                key=key,
                start_datetime=start,
                interval="15 minutes",
            )
        except (requests.RequestException, ValueError):
            continue
        values = {
            pd.Timestamp(t): v
            for t, v in (data.get("data") or {}).items()
            if isinstance(v, (int, float))
        }
        if values:
            series = pd.Series(values).sort_index()
            series.index = pd.DatetimeIndex(series.index).tz_convert(tz).tz_localize(None)
            result[source_id] = series
    return result


def _bands(config: dict) -> dict[str, tuple[float, float]]:
    zones = (config.get("thermal") or {}).get("zones") or {}
    bands = {}
    for source_id, source in ((config.get("devices") or {}).get("heat_sources") or {}).items():
        zone_ids = (source or {}).get("zone_ids") or []
        comfort = ((zones.get(zone_ids[0]) or {}).get("comfort") if zone_ids else None) or {}
        if "min_temperature_c" in comfort and "max_temperature_c" in comfort:
            bands[source_id] = (comfort["min_temperature_c"], comfort["max_temperature_c"])
    return bands


def Overview(eos_host: str, eos_port: Union[str, int], data: Optional[dict] = None) -> FT:
    """The Overview page."""
    server = f"http://{eos_host}:{eos_port}"
    dark = bool(data and data.get("dark") == "true")
    try:
        config = _get(server, "/v1/config")
        summary = _get(server, "/v1/energy-management/plan/summary", hours=24)
        solution = _get(server, "/v1/energy-management/optimization/solution")
    except requests.HTTPError as exc:
        return Error(f"No plan from {server}: {exc}. Run the optimization first.")
    except (requests.RequestException, ValueError) as exc:
        return Error(f"No plan from {server}: {exc}")
    tz = (config.get("general") or {}).get("timezone") or "UTC"
    frame = plan_frame(solution, tz)
    if frame.empty:
        return P("The plan has no slots.", cls="text-center")
    sources = heat_source_ids(set(frame.columns))
    charts = [
        EnergyChart(frame, sources, dark),
        TemperatureChart(frame, sources, _bands(config), _measured(server, config, tz), dark),
        HeatPowerChart(frame, sources, dark),
        BatteryChart(frame, dark),
    ]
    return Grid(
        SummaryCard(summary, tz),
        *[chart for chart in charts if chart is not None],
        Div(P(f"Times in {tz}.", cls="text-xs")),
        cols=1,
    )
