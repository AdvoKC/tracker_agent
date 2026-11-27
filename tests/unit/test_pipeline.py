"""Whole daily run against a fake promisetracker API (real HTTP client, MockTransport)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from promise_monitor.api.client import PromiseTrackerClient
from promise_monitor.config import AppConfig, load_app_config
from promise_monitor.db.base import Base
from promise_monitor.db.models import ChangeEvent, NewsItem, Run
from promise_monitor.notify import MemoryMailer
from promise_monitor.pipeline import DailyRun, PipelineDeps
from tests.conftest import REPO_ROOT
from tests.fakes import BASE_PREFIX, FakeLLM, fixture_handler, load_fixture
from tests.seed import NOW

PRESIDENT = "e447b2f3-867c-4f12-a598-521572567fe7"


class FakeAPI:
    """Discovery fixtures + a mutable presidential meter with promise details."""

    def __init__(self) -> None:
        self.page = load_fixture("api_presidential.json")["data"]
        self.down = False
        self.base = fixture_handler()

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        path = request.url.path[len(BASE_PREFIX) :]
        if path == f"meter/{PRESIDENT}/presidential" or path == "presidential":
            return httpx.Response(200, json={"success": True, "data": self.page, "message": ""})
        if path.startswith("meter/"):
            empty = {"promises": [], "all_meters": [], "promise_count": 0}
            return httpx.Response(200, json={"success": True, "data": empty, "message": ""})
        if path.startswith("view/promise/"):
            pid = path.rsplit("/", 1)[-1]
            item = next(p for p in self.page["promises"] if p["id"] == pid)
            return httpx.Response(
                200, json={"success": True, "data": {**item, "updates": []}, "message": ""}
            )
        return self.base(request)

    def set_status(self, idx: int, status: str) -> str:
        p = self.page["promises"][idx]
        p["status"] = p["last_published_status"] = status
        p["updated_at"] = "2026-11-21T09:00:00.000000Z"
        return str(p["id"])


@pytest.fixture
def cfg() -> AppConfig:
    return load_app_config(REPO_ROOT / "config")


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture
def api() -> FakeAPI:
    return FakeAPI()


NO_NEWS: dict[str, Any] = {"search_queries": ["q"], "results": []}


def make_run(
    session: Session,
    cfg: AppConfig,
    api: FakeAPI,
    mailer: MemoryMailer,
    news: dict[str, Any] = NO_NEWS,
) -> DailyRun:
    client = PromiseTrackerClient(
        cfg.tunables.api,
        transport=httpx.MockTransport(api.handler),
        sleep=lambda _s: None,
        jitter=lambda: 0.0,
    )
    deps = PipelineDeps(
        api=client,
        llm=FakeLLM(by_task={"news_scout": news}),
        mailer=mailer,
        admin_email="admin@x.ng",
    )
    return DailyRun(session, cfg, deps, now=NOW, clock=lambda: NOW)


def found(url: str) -> dict[str, Any]:
    return {
        "search_queries": ["Tinubu ports"],
        "results": [
            {
                "promise_ref": "P1",
                "url": url,
                "outlet": "Daily Post",
                "headline": "FG awards port contract",
                "published_date": "2026-11-18",
                "summary": "The Federal Government awarded the contract.",
                "development_type": "contract_awarded",
                "is_concrete_development": True,
                "relevance": 0.9,
            }
        ],
    }


def test_runs_find_evidence_for_coordinators_and_write_nothing(
    session: Session, cfg: AppConfig, api: FakeAPI
) -> None:
    mailer = MemoryMailer()
    first = make_run(session, cfg, api, mailer).run()
    assert first.status == "ok", (first.stage_errors, first.warnings)
    assert first.stats["meters_active"] == 21
    assert [s for _to, s, _b in mailer.sent if "item(s) to review" in s] == []

    api.set_status(3, "broken")  # a rating change alone is no longer reported
    mailer.sent.clear()
    url = "https://dailypost.ng/fg-awards-port-contract"
    second = make_run(session, cfg, api, mailer, news=found(url)).run()
    assert second.stage_errors == {}, second.stage_errors
    assert second.stats["monitor"]["changed_promises"] == 1  # type: ignore[index]
    # every batch "finds" the same story: one promise gets it, the rest are rejected
    item = session.scalars(select(NewsItem).where(NewsItem.state == "pending")).one()
    assert (item.url, item.state, item.outlet) == (url, "pending", "Nigerian site (dailypost.ng)")
    assert session.scalars(select(ChangeEvent)).all() == []  # nothing until a coordinator accepts
    digest = [b for _to, s, b in mailer.sent if "item(s) to review" in s]
    assert digest and "1 piece(s) of news evidence" in digest[0]
    assert "http://localhost:8800" in digest[0]
    runs = session.scalars(select(Run).where(Run.trigger == "cli:run")).all()
    assert all(r.finished_at for r in runs)


def test_stages_in_order(session: Session, cfg: AppConfig, api: FakeAPI) -> None:
    rep = make_run(session, cfg, api, MemoryMailer()).run()
    assert set(rep.stats) >= {"meters_active", "monitor", "news", "review", "email"}
    for gone in ("verify", "write", "published", "review_push"):
        assert gone not in rep.stats


def test_injected_api_failure_sends_admin_alert(
    session: Session, cfg: AppConfig, api: FakeAPI
) -> None:
    """An alert email arrives on an injected failure."""
    api.down = True
    mailer = MemoryMailer()
    rep = make_run(session, cfg, api, mailer).run()
    assert rep.status == "failed"
    assert "API unreachable" in rep.stage_errors["discover"]
    alerts = [(to, s, b) for to, s, b in mailer.sent if s.startswith("[promise-monitor]")]
    assert len(alerts) == 1
    to, subject, body = alerts[0]
    assert to == ["admin@x.ng"] and "FAILED" in subject
    assert "discover: promisetracker.ng API unreachable" in body
    run = session.scalars(select(Run).where(Run.trigger == "cli:run")).one()
    assert run.status == "failed" and json.dumps(run.stats)


def test_stage_crash_is_isolated(
    session: Session, cfg: AppConfig, api: FakeAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    import promise_monitor.pipeline as pipeline

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("news scout exploded")

    monkeypatch.setattr(pipeline, "run_news_scout", boom)
    mailer = MemoryMailer()
    rep = make_run(session, cfg, api, mailer).run()
    assert rep.status == "degraded"
    assert rep.stage_errors == {"news": "RuntimeError: news scout exploded"}
    assert "notify" not in rep.stage_errors and "review" not in rep.stage_errors
    assert any("news scout exploded" in b for _t, _s, b in mailer.sent)
