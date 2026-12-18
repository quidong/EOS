"""Learned load profiles of home appliances per program.

Covers run detection from a measured power signal, the online learning of profiles
(averaging, moving average, planning length, outliers), persistence, the planning request
with a learned profile and the history import of the Home Assistant adapter.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pendulum
import pytest
from test_requestfixtures import fake_measurement_fixture  # noqa: F401

from akkudoktoreos.adapter.homeassistant import (
    HomeAssistantAdapter,
    hold_entity_changes,
)
from akkudoktoreos.core.ems import EnergyManagementStage
from akkudoktoreos.devices.applianceprofiles import (
    PROFILE_INTERVAL_SECONDS,
    ApplianceProfileStore,
    blend_profiles,
    detect_runs,
    planning_length,
)
from akkudoktoreos.devices.settings.homeappliancesettings import (
    HomeApplianceCommonSettings,
)
from akkudoktoreos.optimization.request.devices import DeviceResolver
from akkudoktoreos.optimization.request.grid import build_time_grid
from akkudoktoreos.utils.datetimeutil import to_datetime

T0 = datetime(2026, 10, 22, 8, 0, tzinfo=timezone.utc)


def _entry(store: ApplianceProfileStore, device_id: str, program: str) -> dict[str, Any]:
    """Return a learned program entry, failing if there is none."""
    entry = store.profile(device_id, program)
    assert entry is not None
    return entry


def wash(start: datetime, heat_w: float = 4200.0, heat_min: int = 20, rest_min: int = 120):
    """Minute samples of a washing cycle: heating, then washing with short pauses."""
    samples = [(start - timedelta(minutes=5), 0.0)]
    for minute in range(heat_min):
        samples.append((start + timedelta(minutes=minute), heat_w))
    for minute in range(heat_min, heat_min + rest_min):
        # drum pauses of 4 min every 20 min stay within the run
        paused = (minute % 20) in (0, 1, 2, 3)
        samples.append((start + timedelta(minutes=minute), 0.0 if paused else 180.0))
    samples.append((start + timedelta(minutes=heat_min + rest_min), 0.0))
    return samples


def test_one_finished_run_is_detected_with_its_program():
    power = wash(T0)
    program = [(T0 - timedelta(minutes=30), 3.0)]
    runs = detect_runs(power, program, now=T0 + timedelta(hours=4))
    assert len(runs) == 1
    run = runs[0]
    assert run.program == "3"
    assert run.start == T0
    assert (run.end - run.start) == timedelta(minutes=140)
    assert run.power_w[0] == pytest.approx(4200.0)
    assert len(run.power_w) == 140 * 60 // PROFILE_INTERVAL_SECONDS
    assert run.energy_wh == pytest.approx(4200 * 20 / 60 + 180 * 120 * 0.8 / 60, rel=0.05)


def test_running_cycle_is_not_learned_yet():
    power = wash(T0)[:60]  # stopped in the middle, still at 180 W
    assert detect_runs(power, now=T0 + timedelta(minutes=62)) == []


def test_short_blips_are_ignored():
    power = [(T0, 0.0), (T0 + timedelta(minutes=1), 500.0), (T0 + timedelta(minutes=3), 0.0)]
    assert detect_runs(power, now=T0 + timedelta(hours=1)) == []


def test_two_runs_and_unknown_program():
    power = wash(T0) + wash(T0 + timedelta(hours=5))
    program = [(T0 + timedelta(hours=4, minutes=50), 7.0)]
    runs = detect_runs(power, program, now=T0 + timedelta(hours=10), program_lookback_seconds=3600)
    assert [r.program for r in runs] == [None, "7"]


# ----------------------------------------------------------------------
# Learning
# ----------------------------------------------------------------------


def test_blend_profiles_continues_the_shorter_profile_with_its_tail():
    # the short profile is continued with its tail mean (100 W), not with zeros
    assert blend_profiles([100.0, 100.0], [300.0, 300.0, 300.0, 300.0], 0.5) == [
        200.0,
        200.0,
        200.0,
    ]
    assert (
        blend_profiles([100.0, 100.0], [300.0, 300.0, 300.0, 300.0], 0.5, length=5) == [200.0] * 5
    )


def test_blending_keeps_the_energy_of_the_tail():
    short = [4000.0] * 4 + [200.0] * 8  # 1 h, 2 h at 200 W
    long = [4000.0] * 4 + [200.0] * 12  # same machine, 20 min longer
    blended = blend_profiles(short, long, 0.5)
    assert len(blended) == 14
    assert blended[-1] == pytest.approx(200.0)  # old behaviour: 100 W (zero padded)
    assert sum(blended) == pytest.approx(4 * 4000 + 10 * 200)


def test_planning_length_is_an_upper_quantile_of_the_durations():
    durations = [7200.0, 7500.0, 8400.0, 7800.0, 7300.0]
    assert planning_length(durations, 1.0) == 28  # longest run, 140 min
    assert planning_length(durations, 0.5) == 25  # median 7500 s
    assert planning_length(durations, 0.8) == 27  # quantile between 7800 and 8400 (7920 s)
    assert planning_length([7200.0], 0.8) == 24


def test_store_averages_first_runs_then_moving_average(tmp_path: Path):
    store = ApplianceProfileStore(tmp_path / "profiles.json")
    runs = [
        detect_runs(
            wash(T0 + timedelta(days=d), heat_w=w),
            [(T0 + timedelta(days=d), 3.0)],
            now=T0 + timedelta(days=d, hours=4),
        )[0]
        for d, w in ((0, 4000.0), (1, 4400.0), (2, 4200.0), (3, 5200.0))
    ]
    assert store.learn("waschmaschine", runs[:2]).learned == 2
    profile = _entry(store, "waschmaschine", "3")
    assert profile is not None
    assert profile["runs"] == 2
    assert profile["power_w"][0] == pytest.approx(4200.0)  # mean of 4000 and 4400
    store.learn("waschmaschine", runs[2:3])
    assert _entry(store, "waschmaschine", "3")["power_w"][0] == pytest.approx(4200.0)
    store.learn("waschmaschine", runs[3:], learning_rate=0.3)
    # fourth run: weight max(1/4, 0.3) = 0.3
    assert _entry(store, "waschmaschine", "3")["power_w"][0] == pytest.approx(
        0.7 * 4200.0 + 0.3 * 5200.0
    )
    assert _entry(store, "waschmaschine", "3")["runs"] == 4


def test_runs_are_learned_once_and_persisted(tmp_path: Path):
    path = tmp_path / "profiles.json"
    store = ApplianceProfileStore(path)
    runs = detect_runs(wash(T0), [(T0, 2.0)], now=T0 + timedelta(hours=4))
    assert store.learn("waschmaschine", runs).learned == 1
    assert not store.learn("waschmaschine", runs)
    store.save()
    reloaded = ApplianceProfileStore(path)
    assert _entry(reloaded, "waschmaschine", "2")["runs"] == 1
    assert not reloaded.learn("waschmaschine", runs)


def _runs(spec):
    """Finished runs, one per (day, heating power, rest minutes)."""
    return [
        detect_runs(
            wash(T0 + timedelta(days=d), heat_w=w, rest_min=rest),
            [(T0 + timedelta(days=d), 3.0)],
            now=T0 + timedelta(days=d, hours=6),
        )[0]
        for d, w, rest in spec
    ]


def test_planning_profile_uses_the_duration_quantile(tmp_path: Path):
    store = ApplianceProfileStore(tmp_path / "profiles.json")
    # 140, 160, 130 and 150 minutes
    store.learn("waschmaschine", _runs([(0, 4200.0, 120), (1, 4200.0, 140), (2, 4200.0, 110)]))
    store.learn("waschmaschine", _runs([(3, 4200.0, 130)]), duration_quantile=1.0)
    profile = _entry(store, "waschmaschine", "3")
    assert profile["duration_s"] == 160 * 60  # longest run
    assert len(profile["power_w"]) == 32
    assert profile["power_w"][-1] == pytest.approx(180.0 * 0.8, rel=0.15)  # washing, not zeros
    assert profile["durations_s"] == [140 * 60, 160 * 60, 130 * 60, 150 * 60]
    store.learn("waschmaschine", _runs([(4, 4200.0, 120)]), duration_quantile=0.5)
    assert _entry(store, "waschmaschine", "3")["duration_s"] == 140 * 60  # median


def test_interrupted_run_is_rejected_as_outlier_and_a_real_change_is_accepted(tmp_path: Path):
    store = ApplianceProfileStore(tmp_path / "profiles.json")
    store.learn("waschmaschine", _runs([(0, 4200.0, 120), (1, 4200.0, 125), (2, 4200.0, 115)]))
    energy = _entry(store, "waschmaschine", "3")["energy_wh"]
    # EOS saw only the first 40 minutes of the fourth run
    truncated = _runs([(3, 4200.0, 120)])[0]
    truncated.power_w = truncated.power_w[:8]
    truncated.end = truncated.start + timedelta(minutes=40)
    outcome = store.learn("waschmaschine", [truncated])
    assert outcome.learned == 0 and outcome.rejected == 1
    assert bool(outcome)  # the store changed (rejection counted) and is saved
    profile = _entry(store, "waschmaschine", "3")
    assert profile["runs"] == 3 and profile["rejected"] == 1
    assert profile["energy_wh"] == energy
    # a new program setting (no heating at all) is rejected twice more, then the
    # profile starts over with the changed program
    cold = _runs([(4, 0.0, 120), (5, 0.0, 120), (6, 0.0, 120), (7, 0.0, 120)])
    outcome = store.learn("waschmaschine", cold)
    assert outcome.rejected == 2 and outcome.learned == 2
    assert outcome.restarted == ["3"]
    profile = _entry(store, "waschmaschine", "3")
    assert profile["runs"] == 2 and profile["rejected"] == 3
    assert profile["energy_wh"] == pytest.approx(cold[-1].energy_wh, rel=0.05)
    assert max(profile["power_w"]) < 1000
    # the check can be switched off
    store2 = ApplianceProfileStore(tmp_path / "profiles2.json")
    store2.learn("waschmaschine", _runs([(0, 4200.0, 120), (1, 4200.0, 125), (2, 4200.0, 115)]))
    assert store2.learn("waschmaschine", [truncated], outlier_tolerance=0).learned == 1


def test_run_at_the_start_of_the_window_is_left_out():
    power = wash(T0)
    runs = detect_runs(power, now=T0 + timedelta(hours=4), window_start=T0 - timedelta(minutes=5))
    assert runs == []
    runs = detect_runs(power, now=T0 + timedelta(hours=4), window_start=T0 - timedelta(hours=1))
    assert len(runs) == 1


def test_corrupt_store_starts_empty(tmp_path: Path):
    path = tmp_path / "profiles.json"
    path.write_text("{not json", encoding="utf-8")
    assert ApplianceProfileStore(path).profile("waschmaschine", "1") is None


# ----------------------------------------------------------------------
# Settings and adapter
# ----------------------------------------------------------------------



# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------


def washer(**settings: Any) -> HomeApplianceCommonSettings:
    """Return a washer with a flat load of 1.2 kWh over three hours."""
    return HomeApplianceCommonSettings.model_validate(
        {"device_id": "washer", "consumption_wh": 1200, "duration_h": 3, **settings}
    )


def test_learning_keys_are_registered_only_with_learning():
    assert "washer.power" not in (washer().measurement_keys or [])
    learning = washer(load_profile_learning={})
    assert "washer.power" in (learning.measurement_keys or [])
    assert "washer.program" in (learning.measurement_keys or [])
    own = washer(
        load_profile_learning={
            "power_measurement_key": "wm.p",
            "program_measurement_key": "wm.prog",
        }
    )
    assert {"wm.p", "wm.prog"} <= set(own.measurement_keys or [])


# ----------------------------------------------------------------------
# Planning request
# ----------------------------------------------------------------------


def _grid(now: Any) -> Any:
    return build_time_grid(
        interval_seconds=900,
        horizon_hours=24,
        tail_horizon_hours=0,
        prediction_hours=48,
        start=now,
        observation=now,
    )


@pytest.mark.asyncio
async def test_planning_uses_the_learned_profile_of_the_program(
    config_eos: Any, fake_measurement: Any, tmp_path: Path
) -> None:
    config_eos.merge_settings_from_dict({"general": {"data_folder_path": str(tmp_path)}})
    now = pendulum.datetime(2026, 11, 3, 18, 0, tz="Europe/Berlin")
    yesterday = now.subtract(hours=20)
    fake_measurement.histories["washer.power"] = [
        (pendulum.instance(t), v) for t, v in wash(yesterday)
    ]
    fake_measurement.histories["washer.program"] = [
        (yesterday.subtract(minutes=30), 3.0),
        (now.subtract(minutes=2), 3.0),
    ]
    resolver = DeviceResolver(_grid(now), {}, {}, 900)
    device = await resolver._learned_profile(washer(load_profile_learning={}))
    assert device.load_profile_interval_seconds == PROFILE_INTERVAL_SECONDS
    assert device.load_profile_power_w is not None
    assert device.load_profile_power_w[0] == pytest.approx(4200.0)
    assert device.consumption_wh is None
    assert (tmp_path / "appliance_profiles.json").exists()
    planned = await resolver._appliance(washer(load_profile_learning={}))
    assert planned is not None
    # 20 min at 4.2 kW plus the washing phase: clearly more than the flat 1.2 kWh
    assert sum(planned.model.run_energy_wh) > 1300

    # a program without a learned profile keeps the configured load
    fake_measurement.histories["washer.program"].append((now.subtract(minutes=1), 9.0))
    device = await resolver._learned_profile(washer(load_profile_learning={}))
    assert device.load_profile_power_w is None
    assert device.consumption_wh == 1200


@pytest.mark.asyncio
async def test_without_learning_or_program_the_configured_load_stays(
    config_eos: Any, fake_measurement: Any, tmp_path: Path
) -> None:
    config_eos.merge_settings_from_dict({"general": {"data_folder_path": str(tmp_path)}})
    now = pendulum.datetime(2026, 11, 3, 18, 0, tz="Europe/Berlin")
    resolver = DeviceResolver(_grid(now), {}, {}, 900)
    plain = washer()
    assert await resolver._learned_profile(plain) is plain
    # learning on, but nothing measured yet: no error, configured load
    device = await resolver._learned_profile(washer(load_profile_learning={}))
    assert device.load_profile_power_w is None
    assert device.consumption_wh == 1200


# ----------------------------------------------------------------------
# Home Assistant history import
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_adapter_imports_the_history_of_marked_keys(config_eos: Any, monkeypatch: Any):
    config_eos.merge_settings_from_dict(
        {
            "devices": {
                "max_home_appliances": 1,
                "home_appliances": {
                    "washer": {
                        "device_id": "washer",
                        "consumption_wh": 1200,
                        "duration_h": 3,
                        "load_profile_learning": {},
                    }
                },
            },
            "adapter": {
                "provider": ["HomeAssistant"],
                "homeassistant": {
                    "device_measurement_entity_ids": {
                        "washer.power": "sensor.washer_power",
                        "washer.program": "sensor.washer_program",
                    },
                    "device_measurement_history_keys": ["washer.power"],
                },
            },
        }
    )
    adapter = HomeAssistantAdapter()
    ems = MagicMock()
    ems.stage.return_value = EnergyManagementStage.DATA_ACQUISITION
    ems.observation_datetime = to_datetime("2026-10-22T10:03:00+02:00")
    object.__setattr__(adapter, "ems", ems)
    monkeypatch.setattr(
        HomeAssistantAdapter, "ems_start_datetime", "2026-10-22T10:00:00+02:00", raising=False
    )
    measurement = MagicMock()
    measurement.record_keys_writable = ["washer.power", "washer.program"]
    measurement.update_value = AsyncMock()
    monkeypatch.setattr(HomeAssistantAdapter, "measurement", measurement, raising=False)
    monkeypatch.setattr(HomeAssistantAdapter, "get_entity_state", lambda self, entity_id: "5")
    calls: list[Any] = []

    def fake_changes(self: Any, entity_id: str, start: Any, end: Any) -> list[Any]:
        # three changes in the 7 minutes before the end of the import
        calls.append((entity_id, start, end))
        return [
            (end.subtract(minutes=7), 0.0),
            (end.subtract(minutes=6), 4200.0),
            (end.subtract(minutes=1), 180.0),
        ]

    monkeypatch.setattr(HomeAssistantAdapter, "get_entity_changes", fake_changes)
    object.__setattr__(adapter, "_history_imported", {})
    await adapter._update_data()
    written = [c.args for c in measurement.update_value.await_args_list]
    power = [(when, value) for (when, key, value) in written if key == "washer.power"]
    # the history with every value held until its change, then the current state
    assert [value for _, value in power] == [0.0, 4200.0, 4200.0, 4200.0, 180.0, 5.0]
    assert any(key == "washer.program" and value == 5.0 for (_, key, value) in written)
    assert [c[0] for c in calls] == ["sensor.washer_power"]
    # the next import continues where the last one ended
    await adapter._update_data()
    assert calls[1][1] == calls[0][2]


def test_held_history_repeats_a_value_until_it_changes():
    start = to_datetime("2026-10-22T07:00:00+00:00")
    changes = [
        (start, 20.0),
        (start.add(minutes=5), 21.0),
        (start.add(minutes=6), None),  # unavailable: no value until the next change
        (start.add(minutes=10), 22.0),
    ]
    samples = hold_entity_changes(changes, start.add(minutes=13), 120)
    assert [(when.minute, value) for when, value in samples] == [
        (0, 20.0),
        (2, 20.0),
        (4, 20.0),
        (5, 21.0),
        (10, 22.0),
        (12, 22.0),
    ]
    assert hold_entity_changes([], start, 120) == []
    with pytest.raises(ValueError):
        hold_entity_changes(changes, start, 0)


def test_entity_history_keeps_numeric_states(config_eos: Any, monkeypatch: Any):
    config_eos.merge_settings_from_dict(
        {"adapter": {"homeassistant": {"base_url": "http://ha:8123", "token": "t"}}}
    )
    response = MagicMock(ok=True)
    response.json.return_value = [
        [
            {"state": "0", "last_changed": "2026-10-22T07:00:00+00:00"},
            {"state": "unavailable", "last_changed": "2026-10-22T07:01:00+00:00"},
            {"state": "4200.5", "last_updated": "2026-10-22T07:02:00+00:00"},
            {"state": "on", "last_changed": "2026-10-22T07:03:00+00:00"},
        ]
    ]
    get = MagicMock(return_value=response)
    monkeypatch.setattr("akkudoktoreos.adapter.homeassistant.requests.get", get)
    samples = HomeAssistantAdapter().get_entity_history(
        "sensor.x", to_datetime("2026-10-22T06:00:00+00:00"), to_datetime("2026-10-22T08:00:00+00:00")
    )
    assert [v for _, v in samples] == [0.0, 4200.5]
    assert get.call_args.args[0].startswith("http://ha:8123/api/history/period/")
    assert get.call_args.kwargs["params"]["filter_entity_id"] == "sensor.x"
