"""Evidence review and the write path (PRD §3.9, §3.10).

The News Scout stores what it finds as ``pending`` news items. A coordinator assigned to the
meter (or a superadmin) decides on the dashboard's Evidence page:

- ``accept()``: the item becomes ``accepted`` and gets ONE ``news_update`` change event in its
  own queued article group. ``dedupe_key`` (UNIQUE) = promise + URL, so the same story is never
  written up twice for a promise. The caller then starts the ``write_update`` job.
- ``reject()``: the item becomes ``rejected`` (reason ``coordinator``). It never comes back:
  ``news_items`` is unique per (promise, URL).

``write_update()`` turns a queued group (accepted evidence or a coordinator brief) into a draft:
1. ``attach_sources()``: the promise page + the event's links (news URL / brief links). Each
   link is fetched best-effort (SafeFetcher, cached ``cache_days``) only to give the Writer the
   article's text. A page that blocks our reader or sits behind a paywall stays citable: the
   coordinator vouched for it by accepting it (and news URLs are grounded in raw search hits).
   A dead link (404, unsafe, unsupported) is not citable. Without a citable link the group is
   ``needs_sources`` and nothing is written.
2. The Writer drafts; ``domain/qa.py`` enforces every house-style rule (≤100 words, closing
   rating line, links only from the citable set, …). The draft lands in review.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from promise_monitor import access
from promise_monitor.access import AccessError
from promise_monitor.agents.writer import Drafter
from promise_monitor.config import AppConfig
from promise_monitor.db.models import (
    Article,
    ArticleGroup,
    ArticleGroupSource,
    ChangeEvent,
    NewsItem,
    PromiseIndex,
    PromiseSnapshot,
    Source,
    User,
)
from promise_monitor.domain.extract import extract
from promise_monitor.domain.fetch import FetchResult
from promise_monitor.domain.hashing import sha256_hex
from promise_monitor.domain.urls import normalize_url
from promise_monitor.llm.base import LLMClient
from promise_monitor.logging_setup import get_logger

log = get_logger(__name__)

NOT_CITABLE = ("broken", "unsafe", "unsupported", "error")


class Fetcher(Protocol):
    def fetch(self, url: str) -> FetchResult: ...


def dedupe_key(promise_id: uuid.UUID, url: str) -> str:
    return sha256_hex(f"{promise_id}|news_update|{url}")


def _pending_item(session: Session, item_id: int, actor: User, now: datetime) -> NewsItem:
    item = session.get(NewsItem, item_id)
    # Not found and not visible look the same: coordinators never learn other meters' data.
    if item is None or not access.can_view(session, actor, item.meter_id, now):
        raise AccessError("evidence not found")
    if item.state != "pending":
        raise AccessError(f"this evidence was already {item.state}")
    idx = session.get(PromiseIndex, item.promise_id)
    if idx is None or not idx.present:
        raise AccessError("this promise is not on the tracker any more")
    return item


def accept(
    session: Session, item_id: int, *, actor: User, now: datetime, note: str | None = None
) -> uuid.UUID:
    """Accept pending evidence; returns the new article group to write up."""
    item = _pending_item(session, item_id, actor, now)
    key = dedupe_key(item.promise_id, item.url)
    if session.scalars(select(ChangeEvent.event_id).where(ChangeEvent.dedupe_key == key)).first():
        raise AccessError("an update from this article already exists for this promise")
    item.state, item.decided_by, item.decided_at = "accepted", actor.user_id, now
    item.decision_note = (note or "").strip()[:1000] or None
    group = ArticleGroup(
        group_id=uuid.uuid4(),
        meter_id=item.meter_id,
        promise_id=item.promise_id,
        state="queued",
        notes=[],
        created_at=now,
    )
    session.add(group)
    session.add(
        ChangeEvent(
            run_id=item.run_id,
            meter_id=item.meter_id,
            promise_id=item.promise_id,
            change_type="news_update",
            news_item_id=item.id,
            score=100,
            score_base=100,
            score_reason=f"evidence accepted by {actor.name}",
            article_group_id=group.group_id,
            dedupe_key=key,
            detected_at=now,
            state="queued",
            requested_by=actor.user_id,
        )
    )
    access.audit(
        session,
        actor,
        "evidence.accept",
        "news_item",
        str(item.id),
        now,
        after={"url": item.url, "note": item.decision_note},
    )
    session.flush()
    return group.group_id


def reject(
    session: Session, item_id: int, *, actor: User, now: datetime, note: str | None = None
) -> None:
    item = _pending_item(session, item_id, actor, now)
    item.state, item.reject_reason = "rejected", "coordinator"
    item.decided_by, item.decided_at = actor.user_id, now
    item.decision_note = (note or "").strip()[:1000] or None
    access.audit(
        session,
        actor,
        "evidence.reject",
        "news_item",
        str(item.id),
        now,
        after={"url": item.url, "note": item.decision_note},
    )
    session.flush()


# --------------------------------------------------------------------------- write path


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _latest_content(session: Session, promise_id: uuid.UUID) -> dict[str, Any]:
    content = session.scalars(
        select(PromiseSnapshot.content)
        .where(PromiseSnapshot.promise_id == promise_id)
        .order_by(PromiseSnapshot.snapshot_id.desc())
        .limit(1)
    ).first()
    return content or {}


class SourceAttacher:
    def __init__(self, session: Session, fetcher: Fetcher, cfg: AppConfig, now: datetime) -> None:
        self.s, self.fetcher, self.now = session, fetcher, now
        self.fcfg = cfg.tunables.fetch
        self.promise_url_tpl = cfg.tunables.api.public_promise_url

    def _promise_page(self, url: str, content: dict[str, Any]) -> Source:
        row = self.s.scalars(select(Source).where(Source.url == url)).first()
        if row is None:
            row = Source(url=url, fetch_status="ok", checked_at=self.now)
            self.s.add(row)
        row.title = str(content.get("title") or "") or None
        row.publisher = "Promise Tracker"
        row.final_url, row.content_type, row.checked_at = url, "application/json", self.now
        self.s.flush()
        return row

    def _fetch(self, url: str, title_hint: str | None) -> Source:
        row = self.s.scalars(select(Source).where(Source.url == url)).first()
        fresh_after = self.now - timedelta(days=self.fcfg.cache_days)
        if row is not None and _aware(row.checked_at) >= fresh_after:
            return row
        res = self.fetcher.fetch(url)
        status: str = res.status
        title = published = publisher = snippet = None
        if res.status == "ok":
            ex = extract(res.body, res.content_type)
            title, published, publisher = ex.title, ex.published_date, ex.publisher
            snippet = ex.text[:2000] or None
            is_html = not (res.content_type or "").startswith("application/pdf")
            if is_html and (ex.paywall_marker or len(ex.text) < self.fcfg.min_text_chars):
                status, snippet = "paywalled", None
        if row is None:
            row = Source(url=url, fetch_status=status, checked_at=self.now)
            self.s.add(row)
        row.final_url, row.http_status, row.content_type = (
            res.final_url,
            res.http_status,
            res.content_type,
        )
        row.fetch_status, row.error = status, res.error
        row.title, row.published_date, row.publisher, row.snippet = (
            title,
            published,
            publisher,
            snippet,
        )
        row.search_title = title_hint
        row.checked_at = self.now
        self.s.flush()
        log.info("source_fetched", url=url, status=status, http=res.http_status)
        return row

    def attach(self, group: ArticleGroup) -> bool:
        """Store the group's sources; ``verified`` if a link is citable, else ``needs_sources``."""
        events = list(
            self.s.scalars(
                select(ChangeEvent).where(
                    ChangeEvent.article_group_id == group.group_id, ChangeEvent.state == "queued"
                )
            )
        )
        content = _latest_content(self.s, group.promise_id)
        links: list[tuple[str, uuid.UUID, str | None]] = []  # url, event, title hint
        for ev in events:
            if ev.change_type == "news_update" and ev.news_item_id is not None:
                n = self.s.get(NewsItem, ev.news_item_id)
                if n is not None:
                    links.append((n.url, ev.event_id, n.search_title or n.headline))
            elif ev.change_type == "coordinator_update":
                links += [(u, ev.event_id, None) for u in ev.brief_urls or []]

        for old in self.s.scalars(
            select(ArticleGroupSource).where(ArticleGroupSource.group_id == group.group_id)
        ):
            self.s.delete(old)
        self.s.flush()

        page_url = normalize_url(self.promise_url_tpl.format(promise_id=group.promise_id))
        assert page_url is not None
        page = self._promise_page(page_url, content)
        self.s.add(
            ArticleGroupSource(
                group_id=group.group_id,
                source_id=page.source_id,
                role="promise_page",
                verdict="verified",
                citable=True,
            )
        )
        notes: list[str] = []
        citable = 0
        seen: set[str] = {page_url}
        for raw, event_id, hint in links:
            url = normalize_url(raw)
            if url is None or url in seen:
                continue
            seen.add(url)
            row = self._fetch(url, hint)
            ok = row.fetch_status not in NOT_CITABLE
            if row.fetch_status in ("blocked", "paywalled"):
                notes.append(f"{url}: our reader was blocked; cited on the coordinator's word")
            elif not ok:
                notes.append(f"{url}: {row.fetch_status} (HTTP {row.http_status}); not cited")
            citable += ok
            self.s.add(
                ArticleGroupSource(
                    group_id=group.group_id,
                    source_id=row.source_id,
                    role="required",
                    event_id=event_id,
                    verdict="verified"
                    if row.fetch_status == "ok"
                    else ("verified_partial" if ok else "broken"),
                    citable=ok,
                )
            )
        group.notes = notes
        group.verified_at = self.now
        group.sufficient = citable > 0
        group.state = "verified" if citable else "needs_sources"
        if not citable:
            for ev in events:
                ev.state = "needs_sources"
        self.s.flush()
        return citable > 0


@dataclass
class WriteOutcome:
    state: str  # group state after the attempt
    article: Article | None
    notes: list[str]


def write_update(
    session: Session,
    group_id: uuid.UUID,
    *,
    fetcher: Fetcher,
    llm: LLMClient,
    cfg: AppConfig,
    now: datetime,
) -> WriteOutcome:
    """Attach sources and draft one queued group. LLM errors propagate (group stays verified)."""
    group = session.get(ArticleGroup, group_id)
    if group is None or group.state not in ("queued", "verified"):
        raise AccessError("update not found, or already written")
    if group.state == "queued":
        SourceAttacher(session, fetcher, cfg, now).attach(group)
    if group.state != "verified":
        return WriteOutcome(group.state, None, list(group.notes or []))
    art = Drafter(
        session,
        llm,
        cfg=cfg.tunables.article,
        banned_terms=cfg.banned_terms,
        public_promise_url=cfg.tunables.api.public_promise_url,
        now=now,
    ).draft(group)
    return WriteOutcome(group.state, art, list(group.notes or []))


def pending_counts(session: Session, run_id: uuid.UUID) -> dict[uuid.UUID, int]:
    """New pending evidence per meter found by ``run_id`` (for the daily digest)."""
    out: dict[uuid.UUID, int] = {}
    for meter_id in session.scalars(
        select(NewsItem.meter_id).where(NewsItem.run_id == run_id, NewsItem.state == "pending")
    ):
        out[meter_id] = out.get(meter_id, 0) + 1
    return out
