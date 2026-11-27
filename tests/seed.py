"""Shared test data: a baselined meter, pending evidence, and a drafted update from it."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from promise_monitor import access, evidence
from promise_monitor.config import AppConfig
from promise_monitor.db.models import Article, NewsItem, PromiseSnapshot, Run, User
from promise_monitor.domain.fetch import FetchResult
from promise_monitor.domain.qa import STATUS_LABELS
from tests.fakes import FakeLLM
from tests.unit.test_extract_fetch import ARTICLE
from tests.unit.test_monitor import METER_ID, FakeSite, Runner
from tests.unit.test_qa import BODY, CLOSER, PDF, PROMISE, VOTES

NOW = datetime(2026, 11, 20, 7, 0, tzinfo=UTC)
EVIDENCE = "https://premiumtimesng.com/news/cama-bill-passes"
PW = "correct horse battery staple 42"


class FakeFetcher:
    def __init__(self, pages: dict[str, FetchResult] | None = None) -> None:
        self.pages = pages or {}
        self.calls: list[str] = []

    def fetch(self, url: str) -> FetchResult:
        self.calls.append(url)
        return self.pages.get(url) or FetchResult(url, url, "broken", 404, None, b"")


def ok(url: str, body: bytes = ARTICLE) -> FetchResult:
    return FetchResult(url, url, "ok", 200, "text/html", body)


def blocked(url: str) -> FetchResult:
    return FetchResult(url, url, "blocked", 403, "text/html", b"")


def baseline(session: Session, cfg: AppConfig, site: FakeSite | None = None) -> uuid.UUID:
    """Snapshot the presidential meter once; return its first promise's id."""
    site = site or FakeSite()
    Runner(session, site, cfg.tunables.monitor)()
    return uuid.UUID(site.ids()[0])


def superadmin(session: Session, email: str = "root@x.ng") -> User:
    existing = session.scalars(select(User).where(User.email == email)).first()
    if existing is not None:
        return existing
    return access.create_user(
        session, email=email, name="Root", role="superadmin", password=PW, actor=None, now=NOW
    )


def add_pending(
    session: Session, promise_id: uuid.UUID, url: str = EVIDENCE, **over: Any
) -> NewsItem:
    run = Run(started_at=NOW, trigger="test")
    session.add(run)
    session.flush()
    fields: dict[str, Any] = {
        "run_id": run.run_id,
        "promise_id": promise_id,
        "meter_id": METER_ID,
        "url": url,
        "outlet": "Premium Times",
        "headline": "House passes CAMA amendment bill at second reading",
        "published_date": date(2026, 11, 18),
        "summary": "The House passed the CAMA (Amendment) Bill at second reading.",
        "development_type": "bill_passed",
        "is_concrete": True,
        "relevance": 0.92,
        "search_grounded": True,
        "search_title": "House passes CAMA amendment bill",
        "state": "pending",
        "found_at": NOW,
    }
    fields.update(over)
    item = NewsItem(**fields)
    session.add(item)
    session.flush()
    return item


def closer(session: Session, promise_id: uuid.UUID) -> str:
    content = session.scalars(
        select(PromiseSnapshot.content)
        .where(PromiseSnapshot.promise_id == promise_id)
        .order_by(PromiseSnapshot.snapshot_id.desc())
        .limit(1)
    ).one()
    label = STATUS_LABELS[str(content.get("status") or "not_yet_rated")]
    return "is rated, " + "\u2018" + label.upper() + ".\u2019"


def good_body(session: Session, promise_id: uuid.UUID, url: str = EVIDENCE) -> str:
    """A house-style body that passes QA for ``promise_id`` citing ``url``."""
    return (
        BODY.replace(PROMISE, f"https://promisetracker.ng/blog/{promise_id}")
        .replace(PDF, url)
        .replace(f"[House Votes and Proceedings of 12 November 2026]({VOTES})", "House records")
        .replace(CLOSER, closer(session, promise_id))
    )


def draft(headline: str, body: str) -> dict[str, Any]:
    return {"headline": headline, "body_markdown": body, "sources_used": [1, 2]}


def written(session: Session, cfg: AppConfig, promise_id: uuid.UUID, actor: User) -> Article:
    """Pending evidence → accepted → drafted (passes QA, ``in_review``)."""
    item = add_pending(session, promise_id)
    group_id = evidence.accept(session, item.id, actor=actor, now=NOW)
    llm = FakeLLM(draft("House CAMA bill passes second reading", good_body(session, promise_id)))
    out = evidence.write_update(
        session,
        group_id,
        fetcher=FakeFetcher({EVIDENCE: ok(EVIDENCE)}),
        llm=llm,
        cfg=cfg,
        now=NOW,
    )
    assert out.article is not None and out.article.state == "in_review", (
        out.article and out.article.qa_flags
    )
    session.commit()
    return out.article
