from __future__ import annotations

from collections.abc import Iterator

import pytest
from typer.testing import CliRunner

from promise_monitor.cli import app

runner = CliRunner()


def test_help_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in ("run", "discover", "news-scan", "write-update", "check-config", "notify-test"):
        assert cmd in result.output
    for gone in ("publish", "verify", "review-sync", "shadow-report", "write-brief"):
        assert f" {gone} " not in result.output


def test_check_config_ok() -> None:
    result = runner.invoke(app, ["check-config"])
    assert result.exit_code == 0, result.output
    assert "states=37" in result.output


@pytest.mark.parametrize(
    "cmd", [["run"], ["monitor"], ["news-scan"], ["write"], ["write-update", "--group", "x"]]
)
def test_db_commands_fail_cleanly_without_db(
    cmd: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PM_DATABASE_URL", raising=False)
    result = runner.invoke(app, cmd)
    assert result.exit_code == 1
    assert "PM_DATABASE_URL" in result.output


def test_notify_test_requires_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PM_ADMIN_EMAIL", "admin@example.org")
    monkeypatch.delenv("PM_SMTP_USER", raising=False)
    monkeypatch.delenv("PM_SMTP_PASSWORD", raising=False)
    result = runner.invoke(app, ["notify-test"])
    assert result.exit_code == 1 and "SMTP not configured" in result.output


def test_db_check_without_url_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PM_DATABASE_URL", raising=False)
    result = runner.invoke(app, ["db-check"])
    assert result.exit_code == 1
    assert "PM_DATABASE_URL" in result.output


def test_daily_run_alerts_when_the_lock_stays_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    import typer

    from promise_monitor import cli

    @contextmanager
    def busy(_engine: object) -> Iterator[bool]:
        yield False

    monkeypatch.setattr(cli, "run_lock", busy)
    monkeypatch.setattr(cli, "DAILY_LOCK_WAIT_SECONDS", 0)
    import time

    monkeypatch.setattr(time, "sleep", lambda _s: None)
    told: list[str] = []
    with pytest.raises(typer.Exit) as exc, cli._exclusive_daily(None, lambda: told.append("x")):  # type: ignore[arg-type]
        raise AssertionError("must not run while the lock is held")
    assert exc.value.exit_code == 0 and told == ["x"]
