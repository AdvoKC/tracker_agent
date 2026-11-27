"""The daily run (PRD §5.2): one function, stage by stage, each stage isolated.

Order:
  housekeeping → heartbeat → submissions_poll → discover → refresh promises → news
  → review (stale drafts) → notify
The run only FINDS evidence. Coordinators accept or reject it on the dashboard's Evidence
page, and each accepted item is written up on demand (``evidence.py``). A stage that raises
is recorded on the RunReport and the run continues where it is safe (e.g. if the tracker API
is down, the promise refresh is skipped but news search and notifications still happen).
Every stage commits its own work.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from promise_monitor.agents.discovery import SiteDownError, apply_discovery, collect
from promise_monitor.agents.monitor import monitor_meter
from promise_monitor.agents.news_scout import run_news_scout
from promise_monitor.api.client import PromiseTrackerClient, RateLimitedError
from promise_monitor.config import AppConfig
from promise_monitor.db.models import Meter, Run
from promise_monitor.evidence import pending_counts
from promise_monitor.llm.base import LLMClient
from promise_monitor.llm.recording import RecordingLLMClient
from promise_monitor.logging_setup import get_logger, prune_logs
from promise_monitor.notify import Mailer, Notifier, RunReport, heartbeat_issues
from promise_monitor.review import mark_stale
from promise_monitor.submissions import ClientFactory, TokenBox, poll

log = get_logger(__name__)


@dataclass
class PipelineDeps:
    api: PromiseTrackerClient
    llm: LLMClient
    mailer: Mailer
    admin_email: str | None
    log_dir: Path | None = None
    token_box: TokenBox | None = None  # PM_TOKEN_KEY (P12 submissions)
    submission_client: ClientFactory | None = None  # token → SubmissionClient


class DailyRun:
    def __init__(
        self,
        session: Session,
        cfg: AppConfig,
        deps: PipelineDeps,
        *,
        now: datetime | None = None,
        force_full: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.s = session
        self.cfg = cfg
        self.deps = deps
        self.now = now or clock()
        self.clock = clock
        self.force_full = force_full
        run = Run(started_at=self.now, trigger="cli:run")
        session.add(run)
        session.commit()
        self.run_row = run
        self.report = RunReport(
            run_id=run.run_id,
            started_at=self.now,
            review_sheet_url=cfg.tunables.review.dashboard_url,
        )
        self.llm = RecordingLLMClient(deps.llm, session, run.run_id)
        self._api_down = False

    # ------------------------------------------------------------------ helpers

    def _stage(self, name: str, fn: Callable[[], None]) -> None:
        log.info("stage_start", stage=name)
        try:
            fn()
            self.s.commit()
        except Exception as exc:
            self.s.rollback()
            self.report.fail_stage(name, f"{type(exc).__name__}: {str(exc)[:300]}")
            log.exception("stage_failed", stage=name)

    def _llm_auth_check(self) -> None:
        if self.llm.auth_failed:
            msg = "Claude login failed: run `claude` interactively and /login on the server"
            if msg not in self.report.urgent:
                self.report.urgent.append(msg)

    # ------------------------------------------------------------------ stages

    def housekeeping(self) -> None:
        removed = prune_logs(self.deps.log_dir, self.cfg.tunables.logs.retention_days, self.now)
        if removed:
            self.report.stats["logs_pruned"] = removed

    def heartbeat(self) -> None:
        self.report.urgent.extend(
            heartbeat_issues(self.s, self.cfg.tunables.notify, self.now, self.run_row.run_id)
        )

    def review(self) -> None:
        """Drafts nobody acted on for ``stale_after_days`` become stale (digest lists them)."""
        for meter_id, rows in mark_stale(self.s, self.cfg, self.clock()).items():
            self.report.stale.setdefault(meter_id, []).extend(rows)
        self.report.stats["review"] = {"stale": sum(len(v) for v in self.report.stale.values())}

    def submissions_poll(self) -> None:
        """What Promise Tracker decided about the articles coordinators sent (PRD §8d)."""
        if not self.cfg.tunables.submissions.enabled or self.deps.submission_client is None:
            return
        res = poll(
            self.s,
            self.cfg,
            box=self.deps.token_box,
            client_for=self.deps.submission_client,
            now=self.clock(),
        )
        for meter_id, lines in res.changed.items():
            self.report.submissions.setdefault(meter_id, []).extend(lines)
        for err in res.errors[:5]:
            self.report.note(err)
        if len(res.errors) > 5:
            self.report.note(f"... and {len(res.errors) - 5} more submission status error(s)")
        self.report.stats["submissions"] = {
            "checked": res.checked,
            "changed": sum(len(v) for v in res.changed.values()),
            "errors": len(res.errors),
        }

    def discover(self) -> None:
        collected = collect(self.deps.api, self.cfg.states)
        try:
            res = apply_discovery(self.s, collected, self.cfg, self.clock())
        except SiteDownError as exc:
            self._api_down = True
            self.report.status = "failed"
            self.report.stage_errors["discover"] = f"promisetracker.ng API unreachable: {exc}"
            return
        for source, err in res.failed_sources.items():
            self.report.degrade(f"discovery source {source} failed: {err[:160]}")
        names = {m.id: m.name for m in self.s.scalars(select(Meter))}
        for mid in res.missing:
            self.report.degrade(f"meter disappeared from the site: {names.get(mid, mid)}")
        for mid in res.reappeared:
            self.report.note(f"meter reappeared: {names.get(mid, mid)}")
        for mid in res.new:
            self.report.note(
                f"new meter discovered (baseline only, no articles yet): {names.get(mid, mid)}"
            )
        self.report.stats["meters_active"] = len(res.active)

    def monitor(self) -> None:
        if self._api_down:
            return
        meters = list(
            self.s.scalars(
                select(Meter)
                .where(Meter.registry_status == "active")
                .order_by(Meter.priority_rank, Meter.name)
            )
        )
        totals = {"changed_promises": 0}
        for m in meters:
            try:
                with self.s.begin_nested():
                    res = monitor_meter(
                        self.s,
                        self.deps.api,
                        m,
                        self.run_row.run_id,
                        self.clock(),
                        self.cfg.tunables.monitor,
                        force_full=self.force_full,
                    )
            except RateLimitedError as exc:
                self.report.degrade(
                    f"rate limited by the tracker API; monitoring stopped early: {exc}"
                )
                break
            except Exception as exc:
                self.report.degrade(
                    f"monitor crashed on {m.name}: {type(exc).__name__}: {str(exc)[:160]}"
                )
                log.exception("meter_crashed", meter_id=str(m.id))
                continue
            self.s.commit()
            if res.status == "skipped":
                self.report.degrade(f"{m.name}: skipped ({'; '.join(res.errors)[:200]})")
            elif res.status == "anomaly":
                ratio = f"{res.change_ratio:.0%}" if res.change_ratio is not None else "?"
                self.report.degrade(
                    f"{m.name}: anomaly guard tripped ({ratio} of promises changed); "
                    "nothing stored. Check the site, then re-run."
                )
            elif res.errors:
                self.report.degrade(f"{m.name}: {len(res.errors)} promise detail fetch(es) failed")
            if res.removed:
                self.report.note(f"{m.name}: {len(res.removed)} promise(s) no longer listed")
            totals["changed_promises"] += len(res.diffs)
        self.report.stats["monitor"] = totals

    def news(self) -> None:
        if not self.cfg.tunables.news.enabled:
            return
        scout = run_news_scout(
            self.s,
            self.llm,
            run_id=self.run_row.run_id,
            now=self.clock(),
            cfg=self.cfg.tunables.news,
            sources=self.cfg.news_sources,
        )
        for meter_id, n in pending_counts(self.s, self.run_row.run_id).items():
            self.report.evidence[meter_id] = n
        if scout.failed_calls:
            self.report.degrade(
                f"news scout: {scout.failed_calls} of {scout.calls} search call(s) failed"
            )
        self._llm_auth_check()
        self.report.stats["news"] = {
            "searched": scout.searched,
            "pending": scout.accepted,
            "rejected": scout.rejected,
        }

    def notify(self) -> None:
        res = Notifier(self.s, self.deps.mailer, admin_email=self.deps.admin_email).notify(
            self.report
        )
        self.report.stats["email"] = {
            "digests": res.digests,
            "admin_alerts": res.admin_alerts,
            "failures": res.failures,
        }

    # ------------------------------------------------------------------ run

    def run(self) -> RunReport:
        structlog.contextvars.bind_contextvars(run_id=str(self.run_row.run_id))
        try:
            self._stage("housekeeping", self.housekeeping)
            self._stage("heartbeat", self.heartbeat)
            self._stage("submissions_poll", self.submissions_poll)
            self._stage("discover", self.discover)
            self._stage("monitor", self.monitor)
            self._stage("news", self.news)
            self._stage("review", self.review)
            self._stage("notify", self.notify)
            self.run_row.status = self.report.status
            self.run_row.finished_at = self.clock()
            self.run_row.stats = _jsonable(
                {
                    **self.report.stats,
                    "stage_errors": self.report.stage_errors,
                    "warnings": self.report.warnings,
                }
            )
            self.s.commit()
        finally:
            structlog.contextvars.clear_contextvars()
        return self.report


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, uuid.UUID | datetime | Path):
        return str(value)
    return value
