"""Background operations started from the dashboard (superadmin; coordinators: writing an
update and searching news for one promise, on meters they can see).

Only a fixed whitelist of commands can run; targets must be UUIDs of existing rows, so no
user text ever reaches a command line. Each job runs ``uv run promise-monitor …`` as a
separate process (same code path, same run lock as cron) and its state/exit code/output tail
are stored in ``jobs``. Exit code 3 = the run lock was busy → state ``busy``.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from promise_monitor import access
from promise_monitor.access import AccessError
from promise_monitor.config import PROJECT_ROOT, NewsConfig
from promise_monitor.db.models import Article, ArticleGroup, Job, Meter, PromiseIndex, User
from promise_monitor.logging_setup import get_logger

log = get_logger(__name__)

KINDS: dict[str, tuple[str, Callable[[str], list[str]], type | None]] = {
    "run": ("Run the full pipeline now", lambda _t: ["run"], None),
    "news_scan_meter": (
        "Search news for this meter",
        lambda t: ["news-scan", "--meter", t],
        Meter,
    ),
    "monitor_meter": (
        "Refresh this meter's promises",
        lambda t: ["monitor", "--meter", t, "--no-full"],
        Meter,
    ),
    "news_scan_promise": (
        "Search news for this promise",
        lambda t: ["news-scan", "--promise", t],
        PromiseIndex,
    ),
    "redraft_article": ("Redraft this article", lambda t: ["redraft", "--article", t], Article),
    "write_update": (
        "Write the update",
        lambda t: ["write-update", "--group", t],
        ArticleGroup,
    ),
}
# Kinds a coordinator may start, for a target on a meter they can currently see.
COORDINATOR_KINDS = frozenset({"write_update", "news_scan_promise"})
# Kinds that spend Claude quota on a person's click: capped per person and per promise.
SEARCH_KIND = "news_scan_promise"
SEARCH_UNCOUNTED = ("busy", "lost")  # never reached Claude (lock busy / dashboard restarted)
OUTPUT_TAIL = 8000

Launcher = Callable[[list[str], Path], tuple[int, str]]


def default_launcher(argv: list[str], cwd: Path) -> tuple[int, str]:
    uv = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
    # Own process group, so a timeout kills uv AND the promise-monitor child it started
    # (an orphan would keep holding the run lock and silently skip the daily runs).
    proc = subprocess.Popen(  # noqa: S603 (fixed whitelist argv, no shell)
        [uv, "run", "--frozen", "promise-monitor", *argv],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=3 * 3600)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        out = (out or "") + "\n[killed: the job ran longer than 3 hours]"
    return proc.returncode, (out or "")[-OUTPUT_TAIL:]


def recover_lost(session: Session, now: datetime) -> int:
    """Jobs left queued/running by a previous dashboard process can't be tracked any more."""
    n = 0
    for job in session.scalars(select(Job).where(Job.state.in_(("queued", "running")))):
        job.state, job.finished_at = "lost", now
        job.output = (
            job.output or ""
        ) + "\n[dashboard restarted while this job ran; check the logs]"
        n += 1
    session.commit()
    return n


def start_job(
    factory: sessionmaker[Session],
    *,
    kind: str,
    target: str | None,
    actor: User,
    now: datetime,
    launcher: Launcher = default_launcher,
    cwd: Path = PROJECT_ROOT,
    wait: bool = False,
    news: NewsConfig | None = None,
) -> uuid.UUID:
    """Start a whitelisted job. ``news`` (the effective config) is required for
    ``news_scan_promise``: its on/off switch, per-person cap and per-promise cooldown."""
    if kind not in KINDS:
        raise AccessError("unknown operation")
    if kind not in COORDINATOR_KINDS:
        access.require_superadmin(actor)
    _label, build, model = KINDS[kind]
    with factory() as s:
        if model is not None:
            try:
                tid = uuid.UUID(str(target))
            except ValueError as exc:
                raise AccessError("invalid target") from exc
            row = s.get(model, tid)
            if row is None:
                raise AccessError("target not found")
            meter_id = getattr(row, "meter_id", None)
            if kind in COORDINATOR_KINDS and not (
                meter_id is not None and access.can_view(s, actor, meter_id, now)
            ):
                raise AccessError("target not found")
            target = str(tid)
        else:
            target = None
        active = s.scalars(
            select(Job).where(
                Job.kind == kind, Job.target == target, Job.state.in_(("queued", "running"))
            )
        ).first()
        if active is not None:
            raise AccessError("that operation is already running")
        if kind == SEARCH_KIND:
            _check_search_limits(s, actor, target, now, news)
        job = Job(
            kind=kind,
            target=target,
            argv=build(target or ""),
            state="queued",
            requested_by=actor.user_id,
            created_at=now,
        )
        s.add(job)
        s.flush()  # assigns job_id, so the audit row points at the job
        access.audit(s, actor, f"job.{kind}", "job", job.job_id, now, after={"target": target})
        s.commit()
        job_id, argv = job.job_id, list(job.argv)

    def work() -> None:
        with factory() as s:
            j = s.get(Job, job_id)
            assert j is not None
            j.state, j.started_at = "running", datetime.now(UTC)
            s.commit()
        try:
            code, output = launcher(argv, cwd)
        except Exception as exc:
            code, output = -1, f"{type(exc).__name__}: {exc}"
        with factory() as s:
            j = s.get(Job, job_id)
            assert j is not None
            j.exit_code, j.output, j.finished_at = code, output, datetime.now(UTC)
            j.state = "done" if code in (0, 2) else "busy" if code == 3 else "failed"
            s.commit()
        log.info("job_finished", kind=kind, state=j.state, exit_code=code)

    if wait:
        work()
    else:
        threading.Thread(target=work, name=f"job-{job_id}", daemon=True).start()
    return job_id


def search_quota(session: Session, actor: User, now: datetime, news: NewsConfig) -> tuple[int, int]:
    """(used, cap) of on-demand promise searches for ``actor`` in the last 24 hours."""
    used = session.scalar(
        select(func.count())
        .select_from(Job)
        .where(
            Job.kind == SEARCH_KIND,
            Job.requested_by == actor.user_id,
            Job.created_at >= now - timedelta(hours=24),
            Job.state.not_in(SEARCH_UNCOUNTED),
        )
    )
    return used or 0, news.searches_per_user_per_day


def search_ready_at(
    session: Session, promise_id: uuid.UUID, now: datetime, news: NewsConfig
) -> datetime | None:
    """When the promise may next be searched on demand, or None if it may be now."""
    last = session.scalar(
        select(func.max(Job.created_at)).where(
            Job.kind == SEARCH_KIND,
            Job.target == str(promise_id),
            Job.state.not_in(SEARCH_UNCOUNTED),
        )
    )
    if last is None:
        return None
    last = last if last.tzinfo else last.replace(tzinfo=UTC)
    ready = last + timedelta(minutes=news.search_cooldown_minutes)
    return ready if ready > now else None


def _check_search_limits(
    session: Session, actor: User, target: str | None, now: datetime, news: NewsConfig | None
) -> None:
    if news is None or target is None:
        raise AccessError("news search is not available here")
    if not news.enabled:
        raise AccessError("news searching is switched off (settings)")
    idx = session.get(PromiseIndex, uuid.UUID(target))
    meter = session.get(Meter, idx.meter_id) if idx is not None else None
    if idx is None or not idx.present or meter is None:
        raise AccessError("this promise is not on the tracker any more")
    if meter.registry_status != "active" or meter.baseline_pending:
        raise AccessError(
            "this meter isn't searched yet (inactive, or waiting for its first refresh)"
        )
    used, cap = search_quota(session, actor, now, news)
    if used >= cap:
        raise AccessError(f"at most {cap} news searches per person per 24 hours")
    if search_ready_at(session, uuid.UUID(target), now, news) is not None:
        raise AccessError(
            f"this promise was searched less than {news.search_cooldown_minutes} minutes ago"
        )
