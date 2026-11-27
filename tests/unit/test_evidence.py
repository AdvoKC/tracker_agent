"""Evidence review: coordinator Accept/Reject, then the agent writes a ≤100-word update."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from promise_monitor import access, evidence
from promise_monitor.access import AccessError
from promise_monitor.config import AppConfig, load_app_config
from promise_monitor.db.base import Base
from promise_monitor.db.models import (
    Article,
    ArticleGroup,
    ArticleGroupSource,
    AuditLog,
    ChangeEvent,
    Meter,
    NewsItem,
    Source,
)
from promise_monitor.llm.base import LLMError
from tests.conftest import REPO_ROOT
from tests.fakes import FakeLLM
from tests.seed import (
    EVIDENCE,
    NOW,
    PW,
    FakeFetcher,
    add_pending,
    baseline,
    blocked,
    draft,
    good_body,
    ok,
    superadmin,
)
from tests.unit.test_access import meter
from tests.unit.test_monitor import METER_ID, T0


@pytest.fixture
def cfg() -> AppConfig:
    return load_app_config(REPO_ROOT / "config")


@pytest.fixture
def s(cfg: AppConfig) -> Iterator[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Meter(
                id=METER_ID,
                meter_type="promise_tracker",
                scope="presidential",
                state_name=None,
                name="President",
                is_current=True,
                registry_status="active",
                baseline_pending=True,
                priority_rank=1,
                source_key="presidential",
                list_endpoint=f"meter/{METER_ID}/presidential",
                public_url="https://promisetracker.ng/presidentialTracker",
                promise_count=53,
                first_seen_at=T0,
                last_seen_at=T0,
                updated_at=T0,
            )
        )
        session.commit()
        yield session


# ----------------------------------------------------------------------------- decisions


def test_accept_creates_one_news_event_in_its_own_group(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    root = superadmin(s)
    item = add_pending(s, pid)
    gid = evidence.accept(s, item.id, actor=root, now=NOW, note=" looks right ")
    assert item.state == "accepted" and item.decided_by == root.user_id
    assert item.decision_note == "looks right"
    ev = s.scalars(select(ChangeEvent)).one()
    assert (ev.change_type, ev.state, ev.news_item_id) == ("news_update", "queued", item.id)
    assert ev.dedupe_key == evidence.dedupe_key(pid, EVIDENCE)
    group = s.get(ArticleGroup, gid)
    assert group is not None and group.state == "queued" and group.promise_id == pid
    assert "evidence.accept" in s.scalars(select(AuditLog.action)).all()


def test_decisions_are_final(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    root = superadmin(s)
    a, b = add_pending(s, pid), add_pending(s, pid, url="https://punchng.com/other")
    evidence.accept(s, a.id, actor=root, now=NOW)
    evidence.reject(s, b.id, actor=root, now=NOW, note="opinion piece")
    assert (b.state, b.reject_reason, b.decision_note) == (
        "rejected",
        "coordinator",
        "opinion piece",
    )
    for item_id in (a.id, b.id):
        for act in (evidence.accept, evidence.reject):
            with pytest.raises(AccessError, match="already"):
                act(s, item_id, actor=root, now=NOW)
    assert s.scalar(select(func.count()).select_from(ChangeEvent)) == 1


def test_same_story_never_written_twice_for_a_promise(s: Session, cfg: AppConfig) -> None:
    """An event already stored for (promise, URL) -- e.g. by the old pipeline -- blocks it."""
    pid = baseline(s, cfg)
    item = add_pending(s, pid)
    s.add(
        ChangeEvent(
            run_id=item.run_id,
            meter_id=METER_ID,
            promise_id=pid,
            change_type="news_update",
            dedupe_key=hashlib.sha256(f"{pid}|news_update|{EVIDENCE}".encode()).hexdigest(),
            detected_at=NOW,
            state="published",
        )
    )
    s.flush()
    with pytest.raises(AccessError, match="already exists"):
        evidence.accept(s, item.id, actor=superadmin(s), now=NOW)


def test_coordinator_only_acts_on_assigned_meters(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    root = superadmin(s)
    kano = meter(s, "Kano")
    bayo = access.create_user(
        s, email="bayo@x.ng", name="Bayo", role="coordinator", password=PW, actor=root, now=NOW
    )
    access.set_primary(s, meter_id=kano.id, user=bayo, actor=root, now=NOW - timedelta(days=1))
    item = add_pending(s, pid)
    for act in (evidence.accept, evidence.reject):
        with pytest.raises(AccessError, match="not found"):
            act(s, item.id, actor=bayo, now=NOW)
    assert item.state == "pending"


# ----------------------------------------------------------------------------- writing


def test_accepted_evidence_becomes_a_draft_citing_it(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    gid = evidence.accept(s, add_pending(s, pid).id, actor=superadmin(s), now=NOW)
    fetcher = FakeFetcher({EVIDENCE: ok(EVIDENCE)})
    llm = FakeLLM(draft("House CAMA bill passes second reading", good_body(s, pid)))
    out = evidence.write_update(s, gid, fetcher=fetcher, llm=llm, cfg=cfg, now=NOW)
    art = out.article
    assert art is not None and art.state == "in_review", art and art.qa_flags
    assert art.word_count <= 100
    assert [r.task for r in llm.requests] == ["writer"]  # no editor pass
    assert fetcher.calls == [EVIDENCE]
    srcs = {src["url"]: src for src in art.writer_input["sources"]}
    assert EVIDENCE in srcs and srcs[EVIDENCE]["snippet"]
    assert [c["type"] for c in art.writer_input["changes"]] == ["news_update"]
    group = s.get(ArticleGroup, gid)
    assert group is not None and group.state == "drafted"


def test_blocked_page_is_still_citable_on_the_coordinators_word(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    gid = evidence.accept(s, add_pending(s, pid).id, actor=superadmin(s), now=NOW)
    llm = FakeLLM(draft("House CAMA bill passes second reading", good_body(s, pid)))
    out = evidence.write_update(
        s,
        gid,
        fetcher=FakeFetcher({EVIDENCE: blocked(EVIDENCE)}),
        llm=llm,
        cfg=cfg,
        now=NOW,
    )
    assert out.article is not None and out.article.state == "in_review"
    ags = s.scalars(
        select(ArticleGroupSource)
        .join(Source, Source.source_id == ArticleGroupSource.source_id)
        .where(Source.url == EVIDENCE)
    ).one()
    assert (ags.verdict, ags.citable) == ("verified_partial", True)
    assert any("blocked" in n for n in out.notes)


def test_dead_link_writes_nothing(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    gid = evidence.accept(s, add_pending(s, pid).id, actor=superadmin(s), now=NOW)
    out = evidence.write_update(
        s,
        gid,
        fetcher=FakeFetcher(),
        llm=FakeLLM(),
        cfg=cfg,
        now=NOW,
    )
    assert out.article is None and out.state == "needs_sources"
    assert s.scalars(select(ChangeEvent.state)).one() == "needs_sources"


def test_qa_still_enforced_over_100_words(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    gid = evidence.accept(s, add_pending(s, pid).id, actor=superadmin(s), now=NOW)
    long = good_body(s, pid).replace("The committee", "The committee " + "really " * 60)
    llm = FakeLLM(default=draft("H", long))
    out = evidence.write_update(
        s,
        gid,
        fetcher=FakeFetcher({EVIDENCE: ok(EVIDENCE)}),
        llm=llm,
        cfg=cfg,
        now=NOW,
    )
    assert out.article is not None and out.article.state == "needs_attention"
    assert any("word" in f for f in out.article.qa_flags)


def test_llm_outage_keeps_sources_and_allows_retry(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    gid = evidence.accept(s, add_pending(s, pid).id, actor=superadmin(s), now=NOW)
    fetcher = FakeFetcher({EVIDENCE: ok(EVIDENCE)})
    with pytest.raises(LLMError):
        evidence.write_update(
            s,
            gid,
            fetcher=fetcher,
            llm=FakeLLM(LLMError("down")),
            cfg=cfg,
            now=NOW,
        )
    group = s.get(ArticleGroup, gid)
    assert group is not None and group.state == "verified"
    llm = FakeLLM(draft("House CAMA bill passes second reading", good_body(s, pid)))
    out = evidence.write_update(s, gid, fetcher=fetcher, llm=llm, cfg=cfg, now=NOW)
    assert out.article is not None
    assert fetcher.calls == [EVIDENCE]  # cached: not fetched again
    with pytest.raises(AccessError, match="already written"):
        evidence.write_update(s, gid, fetcher=fetcher, llm=FakeLLM(), cfg=cfg, now=NOW)
    assert s.scalar(select(func.count()).select_from(Article)) == 1


def test_pending_counts_by_run(s: Session, cfg: AppConfig) -> None:
    pid = baseline(s, cfg)
    item = add_pending(s, pid)
    add_pending(s, pid, url="https://punchng.com/x", run_id=item.run_id, state="rejected")
    assert evidence.pending_counts(s, item.run_id) == {METER_ID: 1}
    assert s.scalar(select(func.count()).select_from(NewsItem)) == 2
