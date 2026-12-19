"""Run requests of home appliances in the terms of upstream EOS (no HA)."""

from datetime import datetime, timedelta, timezone

from custom_components.eos_control.appliance_runs import ApplianceRuns

T0 = datetime(2026, 12, 19, 13, 0, tzinfo=timezone.utc)
DEADLINE = datetime(2026, 12, 19, 18, 30, tzinfo=timezone.utc).timestamp()


def request(power=None, requested=1.0, deadline=DEADLINE, program=None):
    values = {"wm-requested": requested, "wm-deadline": deadline, "wm-power": power}
    if program is not None:
        values["wm-program"] = program
    return values


def test_without_request_mapping_only_power_and_program_are_passed_on():
    runs = ApplianceRuns()
    out = runs.values("wm", {"wm-power": 5.0, "wm-program": 3.0}, T0)
    assert out == {"wm.power": 5.0, "wm.program": 3.0}
    assert runs.deadline_change("wm", {"wm-power": 5.0}) == (False, None)


def test_no_request_means_nothing_to_plan():
    runs = ApplianceRuns()
    out = runs.values("wm", request(requested=0.0), T0)
    assert out["wm.cycles_completed"] == 1.0 and out["wm.run_started_at"] == 0.0


def test_a_request_plans_one_run_and_tracks_it_until_it_is_done():
    runs = ApplianceRuns()
    # requested, not started yet: one run to plan, none in progress
    out = runs.values("wm", request(power=0.5), T0)
    assert out["wm.cycles_completed"] == 0.0 and out["wm.run_started_at"] == 0.0
    # the machine starts
    start = T0 + timedelta(hours=2)
    out = runs.values("wm", request(power=2000.0), start)
    assert out["wm.run_started_at"] == start.timestamp()
    assert out["wm.cycles_completed"] == 0.0
    # a pause below the threshold shorter than the finish time keeps the run
    runs.values("wm", request(power=1800.0), start + timedelta(minutes=35))
    out = runs.values("wm", request(power=2.0), start + timedelta(minutes=40))
    out = runs.values("wm", request(power=150.0), start + timedelta(minutes=45))
    assert out["wm.run_started_at"] == start.timestamp()
    # 10 minutes quiet: done, nothing more to plan while the request stays on
    runs.values("wm", request(power=1.0), start + timedelta(minutes=50))
    out = runs.values("wm", request(power=1.0), start + timedelta(minutes=56))
    assert out["wm.cycles_completed"] == 1.0 and out["wm.run_started_at"] == 0.0
    out = runs.values("wm", request(power=2500.0), start + timedelta(minutes=60))
    assert out["wm.cycles_completed"] == 1.0  # still done until the request ends
    # the request ends: reset, a new request plans again
    runs.values("wm", request(requested=0.0), start + timedelta(minutes=70))
    out = runs.values("wm", request(power=0.0), start + timedelta(minutes=80))
    assert out["wm.cycles_completed"] == 0.0 and out["wm.run_started_at"] == 0.0


def test_deadline_goes_to_the_configuration_once_per_change():
    runs = ApplianceRuns()
    change, value = runs.deadline_change("wm", request())
    assert change and value == "2026-12-19T18:30:00+00:00"
    runs.deadline_sent("wm", value)
    assert runs.deadline_change("wm", request()) == (False, None)
    # request ends: the deadline is cleared
    assert runs.deadline_change("wm", request(requested=0.0)) == (True, None)
    runs.deadline_sent("wm", None)
    assert runs.deadline_change("wm", request(requested=0.0)) == (False, None)


def test_a_finished_run_clears_the_deadline():
    runs = ApplianceRuns()
    runs.deadline_sent("wm", "2026-12-19T18:30:00+00:00")
    runs.values("wm", request(power=2000.0), T0)
    runs.values("wm", request(power=0.0), T0 + timedelta(minutes=11))
    assert runs.deadline_change("wm", request(power=0.0)) == (True, None)


def test_state_survives_storage():
    runs = ApplianceRuns()
    runs.values("wm", request(power=2000.0), T0)
    runs.deadline_sent("wm", "2026-12-19T18:30:00+00:00")
    again = ApplianceRuns.from_dict(runs.as_dict())
    out = again.values("wm", request(power=2000.0), T0 + timedelta(minutes=5))
    assert out["wm.run_started_at"] == T0.timestamp()
    assert again.deadline_change("wm", request()) == (False, None)
    assert ApplianceRuns.from_dict(None).as_dict()["done"] == []
