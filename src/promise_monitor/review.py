"""Coordinator review of drafted updates (dashboard). Nothing here sends anything.

- ``save_edit``: store edited headline/body and re-run the deterministic QA.
- ``approve``: QA must pass on the CURRENT text → ``approved`` (it can then be sent to
  Promise Tracker, see ``submissions.py``). A failing check leaves it ``needs_attention``.
- ``reject``: ``rejected`` — the change is consumed and never redrafted.
- ``dismiss_lead``: close an accepted item whose links all turned out dead (``needs_sources``).
- ``mark_stale``: used by the daily run for reminders.
Every action checks the actor can see the meter and is written to the audit log.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from promise_monitor import access
from promise_monitor.access import AccessError
from promise_monitor.agents.writer import qa_context_from_input
from promise_monitor.config import AppConfig
from promise_monitor.db.models import (
    Article,
    ArticleGroup,
    ChangeEvent,
    User,
)
from promise_monitor.domain.qa import QAReport, check_article

OPEN_STATES = ("in_review", "needs_attention", "stale")


def _guard(session: Session, actor: User, meter_id: uuid.UUID, now: datetime) -> None:
    if not access.can_view(session, actor, meter_id, now):
        raise AccessError("you don't have access to this meter")


def _set_events(session: Session, art: Article, state: str) -> None:
    ids = [uuid.UUID(e) for e in art.event_ids]
    for ev in session.scalars(select(ChangeEvent).where(ChangeEvent.event_id.in_(ids))):
        ev.state = state


def check_text(
    session: Session, art: Article, headline: str, body: str, cfg: AppConfig, now: datetime
) -> QAReport:
    recent = tuple(
        session.scalars(
            select(Article.body_markdown).where(
                Article.promise_id == art.promise_id,
                Article.article_id != art.article_id,
                Article.state.in_(("approved", "published")),
                Article.created_at >= now - timedelta(days=cfg.tunables.article.dedupe_window_days),
            )
        )
    )
    qa = qa_context_from_input(art.writer_input, cfg.tunables.article, cfg.banned_terms, recent)
    return check_article(headline, body, qa)


def save_edit(
    session: Session,
    art: Article,
    *,
    headline: str,
    body: str,
    actor: User,
    cfg: AppConfig,
    now: datetime,
) -> QAReport:
    _guard(session, actor, art.meter_id, now)
    if art.state not in OPEN_STATES:
        raise AccessError(f"this article is {art.state}; it can no longer be edited")
    headline, body = headline.strip(), body.strip()
    rep = check_text(session, art, headline, body, cfg, now)
    before = {"headline": art.headline, "body_markdown": art.body_markdown}
    art.headline, art.body_markdown, art.word_count = headline, body, rep.word_count
    art.qa_flags = rep.issues
    art.state = "in_review" if rep.passed else "needs_attention"
    if before != {"headline": headline, "body_markdown": body}:
        access.audit(
            session,
            actor,
            "article.edit",
            "article",
            art.article_id,
            now,
            before=before,
            after={"headline": headline, "body_markdown": body, "qa_passed": rep.passed},
        )
    session.flush()
    return rep


def approve(
    session: Session,
    art: Article,
    *,
    actor: User,
    cfg: AppConfig,
    now: datetime,
    note: str | None = None,
) -> QAReport:
    _guard(session, actor, art.meter_id, now)
    if art.state not in OPEN_STATES:
        raise AccessError(f"this article is {art.state}; it can't be approved")
    rep = check_text(session, art, art.headline, art.body_markdown, cfg, now)
    art.qa_flags = rep.issues
    if not rep.passed:
        art.state = "needs_attention"
        session.flush()
        return rep
    art.state = "approved"
    art.approved_by, art.approved_at = actor.email, now
    art.decision_note = (note or "").strip()[:1000] or None
    _set_events(session, art, "approved")
    access.audit(
        session,
        actor,
        "article.approve",
        "article",
        art.article_id,
        now,
        after={"note": art.decision_note},
    )
    session.flush()
    return rep


def reject(
    session: Session, art: Article, *, actor: User, now: datetime, note: str | None = None
) -> None:
    _guard(session, actor, art.meter_id, now)
    if art.state not in OPEN_STATES:
        raise AccessError(f"this article is {art.state}; it can't be rejected")
    art.state = "rejected"
    art.decision_note = (note or "").strip()[:1000] or None
    _set_events(session, art, "rejected")
    group = session.get(ArticleGroup, art.article_group_id)
    if group is not None:
        group.state = "rejected"
    access.audit(
        session,
        actor,
        "article.reject",
        "article",
        art.article_id,
        now,
        after={"note": art.decision_note},
    )
    session.flush()


def dismiss_lead(
    session: Session, group: ArticleGroup, *, actor: User, now: datetime, note: str | None = None
) -> None:
    _guard(session, actor, group.meter_id, now)
    if group.state != "needs_sources":
        raise AccessError("only open leads (needs sources) can be dismissed")
    group.state = "rejected"
    for ev in session.scalars(
        select(ChangeEvent).where(ChangeEvent.article_group_id == group.group_id)
    ):
        ev.state = "rejected"
    access.audit(
        session,
        actor,
        "lead.dismiss",
        "group",
        group.group_id,
        now,
        after={"note": (note or "")[:1000]},
    )
    session.flush()


def mark_stale(session: Session, cfg: AppConfig, now: datetime) -> dict[uuid.UUID, list[str]]:
    """Undecided drafts older than ``stale_after_days`` → stale (once). Returns lines by meter."""
    cutoff = now - timedelta(days=cfg.tunables.review.stale_after_days)
    out: dict[uuid.UUID, list[str]] = {}
    for art in session.scalars(
        select(Article).where(
            Article.state.in_(("in_review", "needs_attention")), Article.created_at <= cutoff
        )
    ):
        art.state, art.stale_at = "stale", now
        _set_events(session, art, "stale")
        out.setdefault(art.meter_id, []).append(art.headline)
    session.flush()
    return out


def summary_of(writer_input: dict[str, Any]) -> list[str]:
    lines = []
    for c in writer_input.get("changes") or []:
        t = c.get("type")
        if t == "status_change":
            lines.append(f"Status: {c.get('old_status')} → {c.get('new_status')}")
        elif t == "news_update":
            lines.append(
                f"News: {c.get('outlet')} ({c.get('published_date')}): {c.get('headline')}"
            )
        elif t == "coordinator_update":
            lines.append(f"Coordinator's update: {str(c.get('description', ''))[:160]}")
    return lines
