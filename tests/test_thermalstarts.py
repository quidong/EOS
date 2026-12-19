"""Heat pumps without a start loss: the optimizer is told once that starts cost nothing."""

from typing import Any

from loguru import logger

from akkudoktoreos.optimization.request import thermal


class _Electrical:
    def __init__(self, modelled: bool) -> None:
        self.startup_modelled = modelled


class _HeatPump:
    def __init__(self, electrical: object) -> None:
        self.electrical = electrical


def _pump(electrical: object) -> Any:
    """Stand-in for a heat pump configuration, only its electrical settings are read."""
    return _HeatPump(electrical)


def _messages(call) -> list[str]:
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(str(message)), level="INFO")
    try:
        call()
    finally:
        logger.remove(sink)
    return messages


def test_a_heat_pump_without_start_loss_is_named_once(monkeypatch):
    monkeypatch.setattr(thermal, "_START_LOSS_HINTED", set())
    pump = _pump(None)
    first = _messages(lambda: thermal.hint_missing_start_loss("hp1", pump))
    assert any("Heat pump hp1: starts cost nothing" in m for m in first)
    assert not thermal.hint_missing_start_loss("hp1", pump)  # once per heat pump
    assert thermal.hint_missing_start_loss("hp2", _pump(_Electrical(False)))


def test_a_heat_pump_with_start_loss_is_not_named(monkeypatch):
    monkeypatch.setattr(thermal, "_START_LOSS_HINTED", set())
    messages = _messages(
        lambda: thermal.hint_missing_start_loss("hp1", _pump(_Electrical(True)))
    )
    assert not any("starts cost nothing" in m for m in messages)
