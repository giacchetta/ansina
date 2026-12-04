from __future__ import annotations

import pytest

from ansina.process.tree import kill_tree


def test_kill_tree_signals_the_group_then_every_descendant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, int]] = []
    monkeypatch.setattr(
        "ansina.process.tree.os.killpg", lambda g, _s: sent.append(("pg", g))
    )
    monkeypatch.setattr(
        "ansina.process.tree.os.kill", lambda p, _s: sent.append(("p", p))
    )

    assert kill_tree(10, [11, 12]) == 2
    assert sent == [("pg", 10), ("p", 11), ("p", 12)]


def test_kill_tree_skips_what_is_gone_or_not_ours_and_counts_only_kills(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def killpg(_g: int, _s: int) -> None:
        raise PermissionError

    def kill(pid: int, _s: int) -> None:
        if pid == 11:
            raise ProcessLookupError
        if pid == 12:
            raise PermissionError

    monkeypatch.setattr("ansina.process.tree.os.killpg", killpg)
    monkeypatch.setattr("ansina.process.tree.os.kill", kill)

    assert kill_tree(10, [11, 12, 13]) == 1
