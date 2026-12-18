"""Plan key figures for people: summary, comparison, REST endpoint and EOSdash Overview."""

import json
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from akkudoktoreos.config.config import ConfigEOS
from akkudoktoreos.core.coreabc import get_ems
from akkudoktoreos.optimization import plansummary
from akkudoktoreos.server import eos
from akkudoktoreos.server.dash import overview
from akkudoktoreos.utils.datetimeutil import to_datetime

START = to_datetime("2026-12-18T22:00:00+01:00")


def stamps(count: int) -> list[str]:
    return [START.add(minutes=15 * i).isoformat() for i in range(count)]


def upstream_solution(heat_w: list[float], room: list[float], prices: list[float]) -> dict:
    """Solution as upstream EOS returns it: the thermal plan is in the prediction frame."""
    times = stamps(len(heat_w))
    prediction, solution = {}, {}
    for i, t in enumerate(times):
        prediction[t] = {
            "hp_planned_electric_w": heat_w[i] / 4.0,
            "hp_planned_heat_w": heat_w[i],
            "hp_room_temperature_c": room[i],
            "elec_price_amt_kwh": prices[i],
            "pvforecast_ac_energy_wh": 0.0,
            "loadforecast_energy_wh": 100.0,
        }
        solution[t] = {
            "costs_amt": 0.1,
            "revenue_amt": 0.0,
            "grid_consumption_energy_wh": 250.0,
            "load_energy_wh": 300.0,
            "bat_soc_factor": 0.5 - 0.05 * i,
        }
    return {
        "generated_at": START.isoformat(),
        "prediction": {"data": prediction},
        "solution": {"data": solution},
    }


def test_summary_of_an_upstream_plan():
    # 4 kW heat (1 kW electric) in the two cheapest slots, then off, then on again
    sol = upstream_solution(
        heat_w=[4000.0, 4000.0, 0.0, 4000.0],
        room=[20.0, 21.0, 22.0, 24.0],
        prices=[0.20, 0.21, 0.40, 0.40],
    )
    summary = plansummary.summarize_plan(sol, START, 1.0, {"hp": (19.5, 23.5)})
    assert summary.slots == 4
    assert summary.costs_amt == 0.4 and summary.net_amt == 0.4
    assert summary.grid_import_kwh == 1.0 and summary.load_kwh == 1.2
    assert summary.base_load_kwh == 0.4
    (hp,) = summary.heat_sources
    assert hp.source_id == "hp"
    assert hp.electric_kwh == 0.75  # 3 slots x 1 kW x 0.25 h
    assert hp.heat_kwh == 3.0
    assert hp.starts == 2
    assert hp.cheap_share == pytest.approx(0.667, abs=1e-3)  # cheapest third: 2 of 4 slots
    assert hp.mean_price_amt_kwh == pytest.approx((0.20 + 0.21 + 0.40) / 3, abs=1e-4)
    assert (hp.temperature_min_c, hp.temperature_max_c) == (20.0, 24.0)
    assert hp.hours_outside_comfort == 0.25  # 24 degC in the last slot
    (bat,) = summary.batteries
    assert (bat.soc_start_pct, bat.soc_end_pct, bat.soc_min_pct) == (50.0, 35.0, 35.0)


def test_summary_keeps_to_the_horizon():
    sol = upstream_solution([0.0] * 8, [21.0] * 8, [0.3] * 8)
    summary = plansummary.summarize_plan(sol, START.add(minutes=30), 1.0)
    assert summary.slots == 4
    assert summary.start_datetime == START.add(minutes=30).isoformat()
    assert summary.heat_sources[0].starts == 0
    assert summary.heat_sources[0].cheap_share is None  # nothing planned


def test_summary_of_a_plan_of_the_earlier_fork():
    times = stamps(4)
    data = {
        t: {
            "wbb12_heating_mode": 1.0,
            "wbb12_energy_wh": 500.0 if i < 2 else 0.0,
            "wbb12_rod_energy_wh": 750.0 if i == 3 else 0.0,
            "wbb12_room_temperature_c": 21.0,
            "wbb12_zone_og_heating_mode": 1.0,
            "load_energy_wh": 900.0,
        }
        for i, t in enumerate(times)
    }
    summary = plansummary.summarize_plan({"solution": {"data": data}}, START, 1.0)
    by_id = {s.source_id: s for s in summary.heat_sources}
    assert set(by_id) == {"wbb12", "wbb12_rod"}
    assert by_id["wbb12"].electric_kwh == 1.0 and by_id["wbb12"].starts == 1
    assert by_id["wbb12_rod"].electric_kwh == 0.75
    assert by_id["wbb12"].heat_kwh is None


def test_notes_name_what_makes_two_plans_hard_to_compare():
    own = plansummary.summarize_plan(
        upstream_solution([0.0] * 4, [21.0] * 4, [0.3] * 4), START, 1.0
    )
    other = plansummary.summarize_plan(
        upstream_solution([4000.0] * 4, [21.0] * 4, [0.3] * 4), START, 1.0
    )
    other.base_load_kwh = 2.0
    notes = plansummary.comparison_notes(own, other)
    assert any("hp uses 1.0 kWh in the other plan" in n for n in notes)
    assert any("load forecast differs" in n for n in notes)
    assert plansummary.comparison_notes(own, own) == []


def test_horizon_starts_at_the_current_slot():
    now = to_datetime("2026-12-18T22:07:31+01:00")
    assert plansummary.horizon_start(now) == to_datetime("2026-12-18T22:00:00+01:00")


def test_comparison_url_must_be_a_plain_http_url(config_eos: ConfigEOS):
    config_eos.merge_settings_from_dict({"server": {"plan_comparison_url": "http://eos:8503/"}})
    assert config_eos.server.plan_comparison_url == "http://eos:8503"
    with pytest.raises(ValueError):
        config_eos.merge_settings_from_dict(
            {"server": {"plan_comparison_url": "ftp://user:pw@eos"}}
        )


# ----------------------------------------------------------------------
# REST endpoint
# ----------------------------------------------------------------------


class _Solution:
    def __init__(self, data: dict) -> None:
        self._data = data

    def model_dump_json(self) -> str:
        return json.dumps(self._data)


@pytest.fixture
def plan_now(monkeypatch: pytest.MonkeyPatch) -> dict:
    sol = upstream_solution([4000.0] * 8, [21.0] * 8, [0.3] * 8)
    monkeypatch.setattr(eos, "to_datetime", lambda *a, **k: to_datetime(START))
    monkeypatch.setattr(type(get_ems()), "optimization_solution", lambda self: _Solution(sol))
    return sol


def test_plan_summary_endpoint_with_a_reference(
    config_eos: ConfigEOS, plan_now: dict, monkeypatch: pytest.MonkeyPatch
):
    config_eos.merge_settings_from_dict({"server": {"plan_comparison_url": "http://other:8503"}})
    reference = upstream_solution([0.0] * 8, [20.0] * 8, [0.3] * 8)
    calls: list[str] = []

    def get(url: str, timeout: float) -> Any:
        calls.append(url)
        return Mock(json=lambda: reference, raise_for_status=lambda: None)

    monkeypatch.setattr(eos.requests, "get", get)
    response = TestClient(eos.app).get("/v1/energy-management/plan/summary", params={"hours": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["plan"]["slots"] == 4
    assert body["plan"]["heat_sources"][0]["electric_kwh"] == 1.0
    assert body["reference"]["heat_sources"][0]["electric_kwh"] == 0.0
    assert body["reference_url"] == "http://other:8503"
    assert calls == ["http://other:8503/v1/energy-management/optimization/solution"]
    assert any("hp uses 1.0 kWh in this plan" in n for n in body["notes"])


def test_plan_summary_endpoint_reports_an_unreachable_reference(
    config_eos: ConfigEOS, plan_now: dict, monkeypatch: pytest.MonkeyPatch
):
    import requests

    config_eos.merge_settings_from_dict({"server": {"plan_comparison_url": "http://other:8503"}})

    def get(url: str, timeout: float) -> Any:
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(eos.requests, "get", get)
    body = TestClient(eos.app).get("/v1/energy-management/plan/summary").json()
    assert body["reference"] is None and "refused" in body["reference_error"]
    assert body["plan"]["slots"] == 8


def test_plan_summary_endpoint_without_a_plan(
    config_eos: ConfigEOS, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(type(get_ems()), "optimization_solution", lambda self: None)
    response = TestClient(eos.app).get("/v1/energy-management/plan/summary")
    assert response.status_code == 404
    assert response.json()["title"] == "Plan summary failed"


# ----------------------------------------------------------------------
# EOSdash Overview
# ----------------------------------------------------------------------


@pytest.mark.parametrize("dark", [False, True])
def test_overview_page_renders_summary_and_charts(monkeypatch: pytest.MonkeyPatch, dark: bool):
    from fasthtml.common import to_xml

    sol = upstream_solution([4000.0] * 8, [21.0] * 8, [0.3] * 8)
    own = plansummary.summarize_plan(sol, START, 2.0, {"hp": (19.5, 23.5)})
    summary = {
        "hours": 2.0,
        "plan": json.loads(own.model_dump_json()),
        "reference": json.loads(own.model_dump_json()),
        "reference_error": None,
        "notes": ["The load forecast differs."],
    }
    config = {
        "general": {"timezone": "Europe/Berlin"},
        "devices": {"heat_sources": {"hp": {"zone_ids": ["house"]}}},
        "thermal": {
            "zones": {
                "house": {
                    "room_temperature_measurement_key": "hp.room",
                    "comfort": {"min_temperature_c": 19.5, "max_temperature_c": 23.5},
                }
            }
        },
    }
    measured = {"data": {START.subtract(hours=1).isoformat(): 20.8}}
    answers = {
        "/v1/config": config,
        "/v1/energy-management/plan/summary": summary,
        "/v1/energy-management/optimization/solution": sol,
        "/v1/measurement/series": measured,
    }

    def get(url: str, params: Any = None, timeout: float = 0) -> Any:
        path = next(p for p in answers if url.endswith(p))
        return Mock(json=lambda: answers[path], raise_for_status=lambda: None)

    monkeypatch.setattr(overview.requests, "get", get)
    html = to_xml(overview.Overview("localhost", 8503, {"dark": str(dark).lower()}))
    assert "Plan key figures" in html
    assert "Reference" in html and "The load forecast differs." in html
    for title in ("Planned energy per hour", "Planned temperature", "Planned power", "state of charge"):
        assert title in html


def test_overview_page_without_a_plan(monkeypatch: pytest.MonkeyPatch):
    import requests
    from fasthtml.common import to_xml

    def get(url: str, params: Any = None, timeout: float = 0) -> Any:
        response = requests.Response()
        response.status_code = 404
        return Mock(json=lambda: {}, raise_for_status=Mock(side_effect=requests.HTTPError("404")))

    monkeypatch.setattr(overview.requests, "get", get)
    assert "Run the optimization first" in to_xml(overview.Overview("localhost", 8503))
