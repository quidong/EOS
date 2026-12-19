"""Run requests of home appliances in the terms of upstream EOS (no Home Assistant imports).

The earlier fork planned an appliance only on request: EOS Control sent
``<id>-requested`` (1 = a run is wanted), ``<id>-deadline`` (UNIX time the run must be done
by) and ``<id>-duration``. Upstream EOS (OHMRAKEL42) has no request: it plans
``num_cycles`` runs within the horizon minus the completed ones, with

- the measurement ``<id>.cycles_completed`` (runs done; ``num_cycles`` = nothing to plan),
- the measurement ``<id>.run_started_at`` (UNIX time of the run in progress, 0 = none),
- the configuration value ``devices.home_appliances.<id>.deadline_datetime``,
- the measurements ``<id>.power`` and ``<id>.program`` to learn the load profile.

``ApplianceRuns`` turns the request keys into these. Without a request mapping for a device
nothing is added, so a configuration without requests keeps the behaviour of upstream EOS.
A run starts when the power reaches ``threshold_w`` while a run is requested and ends after
``finish_minutes`` below it; until the request ends the appliance then counts as done.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Optional

DEFAULT_THRESHOLD_W = 20.0
DEFAULT_FINISH_MINUTES = 10.0


@dataclass
class ApplianceRuns:
    """Run state per appliance: start, last time above the threshold, done, deadline sent."""

    started: dict[str, datetime] = field(default_factory=dict)
    last_power: dict[str, datetime] = field(default_factory=dict)
    done: set[str] = field(default_factory=set)
    deadlines: dict[str, Optional[str]] = field(default_factory=dict)
    threshold_w: float = DEFAULT_THRESHOLD_W
    finish_minutes: float = DEFAULT_FINISH_MINUTES

    def values(
        self,
        device_id: str,
        values: Mapping[str, Optional[float]],
        now: datetime,
        num_cycles: int = 1,
    ) -> dict[str, float]:
        """Upstream measurement values of one appliance from the request keys."""
        result: dict[str, float] = {}
        power = values.get(f"{device_id}-power")
        program = values.get(f"{device_id}-program")
        if power is not None:
            result[f"{device_id}.power"] = power
        if program is not None:
            result[f"{device_id}.program"] = program
        requested = values.get(f"{device_id}-requested")
        if requested is None:
            return result
        if requested < 0.5:
            self._reset(device_id)
            result[f"{device_id}.cycles_completed"] = float(num_cycles)
            result[f"{device_id}.run_started_at"] = 0.0
            return result
        if device_id not in self.done and power is not None:
            if power >= self.threshold_w:
                self.started.setdefault(device_id, now)
                self.last_power[device_id] = now
            elif device_id in self.started:
                quiet_since = self.last_power.get(device_id, self.started[device_id])
                if now - quiet_since >= timedelta(minutes=self.finish_minutes):
                    self.done.add(device_id)
                    self.started.pop(device_id, None)
                    self.last_power.pop(device_id, None)
        if device_id in self.done:
            result[f"{device_id}.cycles_completed"] = float(num_cycles)
            result[f"{device_id}.run_started_at"] = 0.0
            return result
        result[f"{device_id}.cycles_completed"] = float(max(num_cycles - 1, 0))
        started = self.started.get(device_id)
        result[f"{device_id}.run_started_at"] = started.timestamp() if started else 0.0
        return result

    def deadline_change(
        self, device_id: str, values: Mapping[str, Optional[float]]
    ) -> tuple[bool, Optional[str]]:
        """Whether the deadline in the EOS configuration must change, and to what.

        The deadline of a requested, not yet finished run is ``<id>-deadline``; otherwise
        none. Returns ``(False, None)`` when the last sent value is still right or the
        device has no request mapping.
        """
        requested = values.get(f"{device_id}-requested")
        if requested is None:
            return False, None
        deadline = values.get(f"{device_id}-deadline")
        wanted = None
        if requested >= 0.5 and device_id not in self.done and deadline:
            wanted = datetime.fromtimestamp(deadline, tz=timezone.utc).isoformat()
        if device_id in self.deadlines and self.deadlines[device_id] == wanted:
            return False, None
        return True, wanted

    def deadline_sent(self, device_id: str, value: Optional[str]) -> None:
        self.deadlines[device_id] = value

    def _reset(self, device_id: str) -> None:
        self.started.pop(device_id, None)
        self.last_power.pop(device_id, None)
        self.done.discard(device_id)

    # -- storage -------------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        return {
            "started": {d: t.isoformat() for d, t in self.started.items()},
            "last_power": {d: t.isoformat() for d, t in self.last_power.items()},
            "done": sorted(self.done),
            "deadlines": dict(self.deadlines),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ApplianceRuns":
        runs = cls()
        if not isinstance(data, dict):
            return runs
        for name in ("started", "last_power"):
            for device_id, stamp in (data.get(name) or {}).items():
                try:
                    parsed = datetime.fromisoformat(stamp)
                except (TypeError, ValueError):
                    continue
                if parsed.tzinfo is not None:
                    getattr(runs, name)[str(device_id)] = parsed
        runs.done = {str(d) for d in data.get("done") or []}
        runs.deadlines = {
            str(d): (v if isinstance(v, str) else None)
            for d, v in (data.get("deadlines") or {}).items()
        }
        return runs
