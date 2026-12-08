"""On-demand news search for one promise ("Search news now" on the promise page).

Same News Scout search and code checks as the daily run, started as a whitelisted job.
Coordinators may start it on meters they can see; every search spends Claude quota, so
there is a per-person daily cap and a per-promise cooldown, enforced in ``jobs.start_job``.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from promise_monitor import jobs, settings_store
from promise_monitor.access import AccessError
from promise_monitor.config import AppConfig
from promise_monitor.db.models import Job, Meter, PromiseIndex, User
from tests.unit.test_dashboard_full import NOW, Launcher, csrf, login
from tests.unit.test_dashboard_full import cfg as cfg  # pytest fixtures
from tests.unit.test_dashboard_full import client as client
from tests.unit.test_dashboard_full import factory as factory
from tests.unit.test_dashboard_full import launcher as launcher
from tests.unit.test_dashboard_full import world as world
from tests.unit.test_monitor import METER_ID


def _user(s: Session, email: str) -> User:
    return s.scalars(select(User).where(User.email == email)).one()


def _start(
    factory: sessionmaker[Session], cfg: AppConfig, email: str, pid: uuid.UUID, **kw: Any
) -> uuid.UUID:
    with factory() as s:
        actor = _user(s, email)
    return jobs.start_job(
        factory,
        kind=jobs.SEARCH_KIND,
        target=str(pid),
        actor=actor,
        now=kw.pop("now", NOW),
        launcher=Launcher(),
        wait=True,
        news=kw.pop("news", cfg.tunables.news),
    )


@pytest.fixture
def searchable(world: dict[str, Any]) -> uuid.UUID:
    pid: uuid.UUID = world["promise"]  # on the seeded President meter, already baselined
    return pid


def test_coordinator_searches_a_promise_from_its_page(
    client: TestClient, searchable: uuid.UUID, launcher: Launcher, factory: sessionmaker[Session]
) -> None:
    login(client, "amina@x.ng")
    page = client.get(f"/promises/{searchable}").text
    assert f'action="/promises/{searchable}/search"' in page
    r = client.post(
        f"/promises/{searchable}/search", data={"csrf": csrf(client, f"/promises/{searchable}")}
    )
    assert r.status_code == 200 and "Searching the news" in r.text
    assert launcher.calls[-1] == ["news-scan", "--promise", str(searchable)]
    with factory() as s:
        job = s.scalars(select(Job).where(Job.kind == jobs.SEARCH_KIND)).one()
        assert job.target == str(searchable) and job.state == "done"
    # cooldown: the button is replaced by a note, and a forced POST is refused
    assert "Searched recently" in r.text
    r = client.post(
        f"/promises/{searchable}/search", data={"csrf": csrf(client, f"/promises/{searchable}")}
    )
    assert "less than 60 minutes ago" in r.text
    assert len(launcher.calls) == 1


def test_other_meters_coordinator_gets_404(
    client: TestClient, factory: sessionmaker[Session], cfg: AppConfig, searchable: uuid.UUID
) -> None:
    login(client, "bayo@x.ng")
    r = client.post(f"/promises/{searchable}/search", data={"csrf": csrf(client, "/overview")})
    assert r.status_code == 404
    with pytest.raises(AccessError, match="not found"):  # the job layer refuses too
        _start(factory, cfg, "bayo@x.ng", searchable)


def test_cooldown_expires(
    factory: sessionmaker[Session], cfg: AppConfig, searchable: uuid.UUID
) -> None:
    _start(factory, cfg, "amina@x.ng", searchable)
    with pytest.raises(AccessError, match="minutes ago"):
        _start(factory, cfg, "amina@x.ng", searchable, now=NOW + timedelta(minutes=59))
    _start(factory, cfg, "amina@x.ng", searchable, now=NOW + timedelta(minutes=61))


def test_daily_cap_per_person(
    factory: sessionmaker[Session], cfg: AppConfig, searchable: uuid.UUID
) -> None:
    news = cfg.tunables.news.model_copy(
        update={"searches_per_user_per_day": 2, "search_cooldown_minutes": 0}
    )
    _start(factory, cfg, "amina@x.ng", searchable, news=news)
    _start(factory, cfg, "amina@x.ng", searchable, news=news)
    with pytest.raises(AccessError, match="at most 2 news searches"):
        _start(factory, cfg, "amina@x.ng", searchable, news=news)
    # a search that never reached Claude (run lock busy) doesn't count
    with factory() as s:
        s.execute(update(Job).values(state="busy"))
        s.commit()
    _start(factory, cfg, "amina@x.ng", searchable, news=news)
    # 24 hours later the cap resets
    _start(factory, cfg, "amina@x.ng", searchable, news=news, now=NOW + timedelta(hours=25))


def test_refused_when_off_not_baselined_or_gone(
    factory: sessionmaker[Session], cfg: AppConfig, searchable: uuid.UUID
) -> None:
    off = cfg.tunables.news.model_copy(update={"enabled": False})
    with pytest.raises(AccessError, match="switched off"):
        _start(factory, cfg, "amina@x.ng", searchable, news=off)
    with factory() as s:
        s.execute(update(Meter).where(Meter.id == METER_ID).values(baseline_pending=True))
        s.commit()
    with pytest.raises(AccessError, match="first refresh"):
        _start(factory, cfg, "amina@x.ng", searchable)
    with factory() as s:
        s.execute(
            update(PromiseIndex).where(PromiseIndex.promise_id == searchable).values(present=False)
        )
        s.commit()
    with pytest.raises(AccessError, match="not on the tracker"):
        _start(factory, cfg, "amina@x.ng", searchable)
    with factory() as s:
        assert not s.scalars(select(Job).where(Job.kind == jobs.SEARCH_KIND)).all()


def test_limits_are_required_and_editable(
    factory: sessionmaker[Session], searchable: uuid.UUID
) -> None:
    with factory() as s:
        amina = _user(s, "amina@x.ng")
    with pytest.raises(AccessError, match="not available"):
        jobs.start_job(
            factory,
            kind=jobs.SEARCH_KIND,
            target=str(searchable),
            actor=amina,
            now=NOW,
            launcher=Launcher(),
            wait=True,
        )
    keys = {spec.key for spec in settings_store.EDITABLE}
    assert {"news.searches_per_user_per_day", "news.search_cooldown_minutes"} <= keys
