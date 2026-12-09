from __future__ import annotations

import pytest

from ansina.heart.tick.snapshot import build_prompt
from ansina.heart.tick.sources.agenda_state import AgendaStateSource
from ansina.opencode.agenda_gates import AgendaFacts, StartGate


def _facts(**overrides: object) -> AgendaFacts:
    values: dict[str, object] = {
        "window_open": True,
        "has_session_today": False,
        "active_runs": 0,
        "intake_paused": False,
        "minutes_since_last_run": None,
        "last_run_outcome": None,
        "runs_today": 0,
        "max_runs_per_day": 6,
        "gate": None,
    }
    values.update(overrides)
    return AgendaFacts(**values)  # type: ignore[arg-type]


class _FakeProbe:
    def __init__(self, facts: AgendaFacts) -> None:
        self._facts = facts
        self.calls = 0

    def facts(self) -> AgendaFacts:
        self.calls += 1
        return self._facts


def _texts(facts: AgendaFacts) -> list[str]:
    return [item.text for item in AgendaStateSource(_FakeProbe(facts)).collect()]


def test_exactly_five_items_in_one_named_priority_band() -> None:
    items = AgendaStateSource(_FakeProbe(_facts())).collect()

    assert len(items) == 5
    assert {item.source for item in items} == {"agenda_state"}
    assert {item.priority for item in items} == {20}


def test_the_band_sits_between_the_nominal_and_the_fault_bands() -> None:
    (priority,) = {
        item.priority for item in AgendaStateSource(_FakeProbe(_facts())).collect()
    }

    # `OpencodeStateSource` fault = 50, `DaemonStateSource` nominal = 10.
    assert 10 < priority < 50


def test_window_open_executor_idle_no_run_today_reads_as_work_pending() -> None:
    texts = _texts(_facts())

    assert texts[0] == (
        "Work is pending: the work window is open and the executor is idle. "
        "No run has started today."
    )
    assert "Work window: open (a work day, inside work hours)." in texts
    assert "OpenCode executor: idle. Intake open." in texts
    assert "Today's OpenCode session: not started yet. 0 of 6 runs used today." in texts


def test_work_is_still_pending_without_the_no_run_today_clause_later_in_the_day() -> (
    None
):
    texts = _texts(_facts(runs_today=2, has_session_today=True))

    assert texts[0] == (
        "Work is pending: the work window is open and the executor is idle."
    )
    assert "Today's OpenCode session: already started. 2 of 6 runs used today." in texts


@pytest.mark.parametrize("gate", list(StartGate), ids=lambda gate: gate.value)
def test_every_closed_gate_reads_as_no_work_should_start(gate: StartGate) -> None:
    first = _texts(_facts(gate=gate))[0]

    assert first.startswith("No work should start now: ")
    assert "pending" not in first


def test_a_closed_window_is_reported() -> None:
    texts = _texts(_facts(window_open=False, gate=StartGate.OUTSIDE_WINDOW))

    assert "Work window: closed." in texts


def test_a_busy_executor_and_paused_intake_are_reported() -> None:
    texts = _texts(
        _facts(active_runs=2, intake_paused=True, gate=StartGate.INTAKE_PAUSED)
    )

    assert "OpenCode executor: busy (2 run(s) active). Intake paused." in texts


def test_the_last_run_is_reported_with_its_age_and_outcome() -> None:
    texts = _texts(_facts(minutes_since_last_run=42.4, last_run_outcome="failed"))

    assert "Last OpenCode run ended 42 minute(s) ago: failed." in texts


def test_no_finished_run_is_reported_plainly() -> None:
    assert "No OpenCode run has finished recently." in _texts(_facts())


def test_collect_reads_the_probe_fresh_every_call() -> None:
    probe = _FakeProbe(_facts())
    source = AgendaStateSource(probe)

    source.collect()
    source.collect()

    assert probe.calls == 2


def test_nothing_about_the_board_or_a_prompt_is_in_the_snapshot() -> None:
    joined = " ".join(_texts(_facts()))

    for word in ("board", "kickoff", "task", "issue"):
        assert word not in joined.lower()


def test_the_items_fit_through_build_prompt() -> None:
    items = AgendaStateSource(_FakeProbe(_facts())).collect()

    prompt = build_prompt(items, token_count=len, budget_tokens=2000)

    assert prompt.items_dropped == 0
    assert prompt.items_included == 5
