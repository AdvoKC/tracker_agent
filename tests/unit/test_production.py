from __future__ import annotations

from pathlib import Path

from sqlalchemy import create_engine

from promise_monitor.db.lock import run_lock
from promise_monitor.logging_setup import prune_logs
from tests.seed import NOW


def test_lock_is_a_noop_on_sqlite() -> None:
    with run_lock(create_engine("sqlite://")) as got:
        assert got is True


def test_prune_logs(tmp_path: Path) -> None:
    for name in (
        "2026-01-01.jsonl",
        "2026-11-10.jsonl",
        "eval-writer-20260101T000000.json",
        "notes.txt",
    ):
        (tmp_path / name).write_text("x")
    assert prune_logs(tmp_path, 90, NOW) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == ["2026-11-10.jsonl", "notes.txt"]
    assert prune_logs(None, 90, NOW) == 0
