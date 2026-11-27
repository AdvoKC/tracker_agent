from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from promise_monitor import evidence
from promise_monitor.agents.writer import Drafter, run_draft_loop
from promise_monitor.config import AppConfig, load_app_config
from promise_monitor.db.models import Article, ArticleGroup, ChangeEvent
from promise_monitor.domain.qa import QAContext
from promise_monitor.evals import build_cases, qa_context
from promise_monitor.evidence import SourceAttacher
from promise_monitor.llm.base import LLMError
from tests.conftest import REPO_ROOT
from tests.fakes import FakeLLM
from tests.seed import (
    EVIDENCE,
    NOW,
    FakeFetcher,
    add_pending,
    baseline,
    good_body,
    ok,
    superadmin,
)
from tests.unit.test_monitor import session as session
from tests.unit.test_qa import BODY, HEADLINE, PDF, PROMISE, VOTES


@pytest.fixture
def app_cfg() -> AppConfig:
    return load_app_config(REPO_ROOT / "config")


def draft(headline: str = HEADLINE, body: str = BODY) -> dict[str, Any]:
    return {"headline": headline, "body_markdown": body, "sources_used": [1, 2]}


def sample_qa(app_cfg: AppConfig) -> QAContext:
    return QAContext(
        citable_urls=frozenset({PROMISE, PDF, VOTES}),
        promise_url=PROMISE,
        current_status="in_the_works",
        old_status=None,
        has_status_change=False,
        banned_terms=app_cfg.banned_terms,
        min_words=60,
        max_words=100,
    )


def test_passes_first_time(app_cfg: AppConfig) -> None:
    llm = FakeLLM(draft())
    res = run_draft_loop(llm, {"x": 1}, sample_qa(app_cfg), app_cfg.tunables.article)
    assert res.passed and res.attempts == 1 and res.issues == []
    assert [r.task for r in llm.requests] == ["writer"]  # no LLM editor pass


def test_qa_failure_feeds_back(app_cfg: AppConfig) -> None:
    bad = draft(body=BODY + " Sadly this is extra.")
    llm = FakeLLM(draft(body=bad["body_markdown"]), draft())
    res = run_draft_loop(llm, {"x": 1}, sample_qa(app_cfg), app_cfg.tunables.article)
    assert res.passed and res.attempts == 2
    assert [r.task for r in llm.requests] == ["writer", "writer"]
    assert "editor_feedback" in llm.requests[1].user
    assert any("sadly" in i for i in res.history[0])


def test_gives_up_after_max_rewrites_keeping_best(app_cfg: AppConfig) -> None:
    worse = draft(body="Too short.")
    nearly = draft(body=BODY + " Sadly.")
    llm = FakeLLM(worse, nearly, worse, worse)
    res = run_draft_loop(llm, {"x": 1}, sample_qa(app_cfg), app_cfg.tunables.article)
    assert not res.passed
    assert res.attempts == app_cfg.tunables.article.max_rewrites + 1
    assert res.body == nearly["body_markdown"]  # fewest issues wins
    assert res.issues and all(isinstance(i, str) for i in res.issues)


def test_llm_error_propagates(app_cfg: AppConfig) -> None:
    with pytest.raises(LLMError):
        run_draft_loop(FakeLLM(LLMError("x")), {}, sample_qa(app_cfg), app_cfg.tunables.article)


def test_eval_cases_build_and_have_valid_contexts(app_cfg: AppConfig) -> None:
    cases = build_cases()
    assert len(cases) >= 9
    assert {c.name.split(":")[1] for c in cases} >= {"news", "brief", "verified_partial"}
    for c in cases:
        qa = qa_context(c, app_cfg.banned_terms, 95, 105)
        assert qa.promise_url in qa.citable_urls
        assert len(qa.citable_urls) >= 2


# ----------------------------------------------------------------------------- DB drafter


def accepted_group(session: Session, app_cfg: AppConfig) -> tuple[uuid.UUID, uuid.UUID]:
    """Baseline, accept one news item, attach its sources: a ``verified`` group."""
    pid = baseline(session, app_cfg)
    item = add_pending(session, pid)
    gid = evidence.accept(session, item.id, actor=superadmin(session), now=NOW)
    group = session.get(ArticleGroup, gid)
    assert group is not None
    SourceAttacher(session, FakeFetcher({EVIDENCE: ok(EVIDENCE)}), app_cfg, NOW).attach(group)
    session.commit()
    return gid, pid


def drafter(session: Session, llm: FakeLLM, app_cfg: AppConfig) -> Drafter:
    return Drafter(
        session,
        llm,
        cfg=app_cfg.tunables.article,
        banned_terms=app_cfg.banned_terms,
        public_promise_url=app_cfg.tunables.api.public_promise_url,
        now=NOW,
    )


def test_drafter_builds_input_from_citable_sources_only(
    session: Session, app_cfg: AppConfig
) -> None:
    gid, _pid = accepted_group(session, app_cfg)
    llm = FakeLLM(draft("H", "short"), default=draft("H", "short"))
    res = drafter(session, llm, app_cfg).run()
    assert res.needs_attention == 1  # the canned body can't pass QA for this promise
    art = session.scalars(select(Article)).one()
    urls = [s["url"] for s in art.writer_input["sources"]]
    assert EVIDENCE in urls and any("promisetracker.ng/blog/" in u for u in urls)
    assert [c["type"] for c in art.writer_input["changes"]] == ["news_update"]
    assert art.qa_flags and art.rewrite_count == app_cfg.tunables.article.max_rewrites
    group = session.get(ArticleGroup, gid)
    assert group is not None and group.state == "drafted"
    assert set(
        session.scalars(select(ChangeEvent.state).where(ChangeEvent.article_group_id == gid))
    ) == {"drafted"}


def test_drafter_in_review_when_draft_passes(session: Session, app_cfg: AppConfig) -> None:
    _gid, pid = accepted_group(session, app_cfg)
    llm = FakeLLM(draft("House CAMA bill passes second reading", good_body(session, pid)))
    res = drafter(session, llm, app_cfg).run()
    art = session.scalars(select(Article)).one()
    assert res.in_review == 1, art.qa_flags
    assert len(art.source_ids) == 2


def test_drafter_defers_on_llm_outage(session: Session, app_cfg: AppConfig) -> None:
    gid, _pid = accepted_group(session, app_cfg)
    res = drafter(session, FakeLLM(LLMError("down")), app_cfg).run()
    assert res.deferred == 1
    group = session.get(ArticleGroup, gid)
    assert group is not None and group.state == "verified"
    assert session.scalars(select(Article)).first() is None


def test_one_article_per_group_ever(session: Session, app_cfg: AppConfig) -> None:
    accepted_group(session, app_cfg)
    drafter(session, FakeLLM(default=draft("H", "short")), app_cfg).run()
    again = drafter(session, FakeLLM(), app_cfg).run()  # any LLM call would fail
    assert again.groups == 0
