"""P12 domain: tokens, who may send, sending, polling, and self-update suppression (PRD §8d)."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any, cast

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from promise_monitor import access, review, submissions
from promise_monitor.access import AccessError
from promise_monitor.api.submissions import Pacer, SubmissionClient
from promise_monitor.config import AppConfig
from promise_monitor.db.models import (
    Article,
    AuditLog,
    Meter,
    PromiseIndex,
    PromiseSnapshot,
    PtSubmission,
    PtToken,
    User,
)
from promise_monitor.domain.qa import STATUS_LABELS
from promise_monitor.notify import MemoryMailer
from promise_monitor.pipeline import DailyRun, PipelineDeps
from promise_monitor.submissions import TokenBox
from tests.fake_submissions import FakeSubmissionBackend, FakeToken, with_submissions
from tests.fakes import FakeLLM
from tests.unit.test_dashboard_full import NOW, cfg, factory, world  # noqa: F401 (fixtures)
from tests.unit.test_monitor import METER_ID

TOKEN = "ptsub_" + "k" * 40
OTHER = "ptsub_" + "o" * 40
SECOND = "ptsub_" + "n" * 40


@pytest.fixture
def on(cfg: AppConfig) -> AppConfig:  # noqa: F811
    return with_submissions(cfg)


@pytest.fixture
def box() -> TokenBox:
    return TokenBox(Fernet.generate_key().decode())


@pytest.fixture
def backend(world: dict[str, Any]) -> FakeSubmissionBackend:  # noqa: F811
    b = FakeSubmissionBackend(
        promise_meters={str(world["promise"]): str(METER_ID)},
        ratings={str(world["promise"]): "not_yet_rated"},  # as in the seeded snapshot
    )
    b.tokens[TOKEN] = FakeToken(meter_ids=[str(METER_ID)])
    b.tokens[OTHER] = FakeToken(meter_ids=[str(world["kano"])], email="bayo@x.ng")
    b.tokens[SECOND] = FakeToken(meter_ids=[str(METER_ID)], email="Amina@X.ng ")
    return b


def factory_for(backend: FakeSubmissionBackend, conf: AppConfig) -> submissions.ClientFactory:
    pacer = Pacer(1.0, sleep=lambda _s: None, clock=lambda: 0.0)

    def make(token: str) -> SubmissionClient:
        return SubmissionClient(
            conf.tunables.submissions,
            conf.tunables.api,
            token,
            transport=backend.transport(),
            pacer=pacer,
            jitter=lambda: 0.0,
        )

    return make


def user(s: Session, email: str) -> User:
    return s.scalars(select(User).where(User.email == email)).one()


def approved(s: Session, world: dict[str, Any], cfg: AppConfig) -> Article:  # noqa: F811
    art = s.get(Article, world["article"])
    assert art is not None
    rep = review.approve(s, art, actor=user(s, "amina@x.ng"), cfg=cfg, now=NOW)
    assert rep.passed, rep.issues
    return art


def with_token(
    s: Session, email: str, raw: str, box: TokenBox, backend: FakeSubmissionBackend, conf: AppConfig
) -> PtToken:
    return submissions.save_token(
        s, user(s, email), raw, box=box, client_for=factory_for(backend, conf), now=NOW
    )


# ----------------------------------------------------------------------------- tokens


def test_token_is_stored_encrypted_and_never_in_the_audit_log(
    factory: sessionmaker[Session],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        tok = with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        s.commit()
        assert tok.token_ciphertext != TOKEN and TOKEN not in tok.token_ciphertext
        assert box.decrypt(tok.token_ciphertext, tok.user_id) == TOKEN
        # a ciphertext moved onto someone else's row doesn't decrypt for them
        with pytest.raises(AccessError, match="doesn't belong to you"):
            box.decrypt(tok.token_ciphertext, user(s, "bayo@x.ng").user_id)
        assert tok.last4 == TOKEN[-4:] and tok.meter_ids == [str(METER_ID)]
        dumped = json.dumps([[a.before, a.after] for a in s.scalars(select(AuditLog))])
        assert TOKEN not in dumped


def test_new_token_replaces_the_old_one(
    factory: sessionmaker[Session],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        first = with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        second = with_token(s, "amina@x.ng", SECOND, box, backend, on)  # email case/space ok
        # the old key is superseded (still checks its own updates), not revoked
        assert first.superseded_at == NOW and first.revoked_at is None
        assert second.revoked_at is None and second.superseded_at is None
        assert submissions.active_token(s, user(s, "amina@x.ng").user_id, NOW) is second
        assert submissions.remove_token(s, user(s, "amina@x.ng"), NOW)
        assert submissions.active_token(s, user(s, "amina@x.ng").user_id, NOW) is None


@pytest.mark.parametrize(
    ("raw", "setup", "msg"),
    [
        ("short", None, "doesn't look like"),
        ("ptsub_" + "z" * 40, None, "token check failed"),
        (TOKEN, {"scopes": ["read"]}, "missing scope"),
        (TOKEN, {"expires_at": "2026-01-01T00:00:00+00:00"}, "expired"),
        (TOKEN, {"email": "someone.else@x.ng"}, "different email"),
        (TOKEN, {"email": None}, "which account"),
    ],
)
def test_bad_tokens_are_refused(
    factory: sessionmaker[Session],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
    raw: str,
    setup: dict[str, Any] | None,
    msg: str,
) -> None:
    for k, v in (setup or {}).items():
        setattr(backend.tokens[TOKEN], k, v)
    with factory() as s, pytest.raises(AccessError, match=msg):
        with_token(s, "amina@x.ng", raw, box, backend, on)


def test_no_token_key_means_no_tokens(
    factory: sessionmaker[Session],  # noqa: F811
    on: AppConfig,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s, pytest.raises(AccessError, match="PM_TOKEN_KEY"):
        submissions.save_token(
            s,
            user(s, "amina@x.ng"),
            TOKEN,
            box=None,
            client_for=factory_for(backend, on),
            now=NOW,
        )


# ----------------------------------------------------------------------------- sending


def publish(
    s: Session,
    art: Article,
    email: str,
    conf: AppConfig,
    box: TokenBox | None,
    backend: FakeSubmissionBackend,
    *,
    rating_confirmed: bool = False,
) -> PtSubmission:
    return submissions.publish(
        s,
        art,
        actor=user(s, email),
        cfg=conf,
        box=box,
        client_for=factory_for(backend, conf),
        now=NOW,
        rating_confirmed=rating_confirmed,
    )


def rerate(art: Article, new: str, label: str) -> None:
    """Turn the seeded news draft into a coordinator re-rating (Not Yet Rated → ``new``)."""
    wi = dict(art.writer_input)
    wi["promise"] = {**wi["promise"], "current_status": label}
    wi["changes"] = [
        {"type": "status_change", "old_status": "Not Yet Rated", "new_status": label},
        *wi["changes"],
    ]
    art.writer_input = wi
    old = "is rated, \u2018NOT YET RATED.\u2019"
    assert old in art.body_markdown
    art.body_markdown = art.body_markdown.replace(
        old, f"is now rated, \u2018{label.upper()}.\u2019"
    )
    assert new in STATUS_LABELS


def test_assigned_coordinator_publishes_live_once(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        amina = user(s, "amina@x.ng")
        assert submissions.blockers(s, art, amina, on, NOW, box=box) == []
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        s.commit()
        assert sub.remote_state == "published" and sub.submitted_by == amina.user_id
        assert sub.remote_id == sub.remote_update_id and sub.remote_id in backend.updates
        assert art.state == "published" and art.published_at is not None
        req = backend.requests[-1]
        assert req.headers["idempotency-key"] == str(art.article_id)
        body = json.loads(req.content)
        assert body["meter_id"] == str(METER_ID) and body["promise_id"] == str(art.promise_id)
        # on the promise's own page the closing line doesn't link to itself
        assert "[This promise](" in art.body_markdown
        assert "[This promise](" not in body["body_markdown"]
        assert (
            body["body_markdown"]
            .rstrip()
            .endswith("This promise is rated, \u2018NOT YET RATED.\u2019")
        )
        assert body["update_type"] == "update"
        # every update records the rating; this one keeps it
        assert (body["status"], body["previous_status"]) == ("not_yet_rated", "not_yet_rated")
        assert body["rating_source_url"] is None
        assert (sub.rating_from, sub.rating_to) == ("not_yet_rated", "not_yet_rated")
        assert not set(body) & {"rating", "last_published_status"}
        assert "<script" not in body["body_html"] and "<a href=" in body["body_html"]
        assert body["sources"] and body["external_ref"].endswith(str(art.article_id))
        assert "Promise Tracker" not in sub.body_text  # plain text, links → anchor text
        # a second publish is refused and makes no request
        n = len(backend.requests)
        with pytest.raises(AccessError, match="already published"):
            publish(s, art, "amina@x.ng", on, box, backend)
        assert len(backend.requests) == n and len(backend.updates) == 1
        actions = [a.action for a in s.scalars(select(AuditLog))]
        assert "pt_update.publish" in actions and "pt_update.refused" in actions


def test_retry_after_lost_commit_reuses_the_live_update(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    """The POST succeeded but our commit didn't: publishing again must not duplicate it."""
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        with factory_for(backend, on)(TOKEN) as c:
            first = c.publish(
                submissions.build_payload(s, art), idempotency_key=str(art.article_id)
            )
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        assert sub.remote_id == first.update_id and len(backend.updates) == 1


def test_unpublish_by_the_assigned_coordinator_only(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    make = factory_for(backend, on)
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        with_token(s, "bayo@x.ng", OTHER, box, backend, on)
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        with pytest.raises(AccessError, match="assigned"):
            submissions.unpublish(
                s, art, actor=user(s, "bayo@x.ng"), cfg=on, box=box, client_for=make, now=NOW
            )
        assert backend.updates[sub.remote_id]["state"] == "published"
        submissions.unpublish(
            s,
            art,
            actor=user(s, "amina@x.ng"),
            cfg=on,
            box=box,
            client_for=make,
            now=NOW,
            note="figure was wrong",
        )
        assert backend.updates[sub.remote_id]["state"] == "unpublished"
        assert (sub.remote_state, sub.reviewer_note) == ("withdrawn", "figure was wrong")
        # final: can't be published again, and unpublishing twice is refused
        assert any("unpublished" in r for r in _refusal(s, art, "amina@x.ng", on, box))
        with pytest.raises(AccessError, match="isn't live"):
            submissions.unpublish(
                s, art, actor=user(s, "amina@x.ng"), cfg=on, box=box, client_for=make, now=NOW
            )
        actions = [a.action for a in s.scalars(select(AuditLog))]
        assert "pt_update.unpublish" in actions and "pt_update.unpublish_refused" in actions


def test_a_draft_written_against_an_old_rating_is_refused(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        wi = dict(art.writer_input)
        wi["promise"] = {**wi["promise"], "current_status": "Kept"}  # drafted when it was Kept
        art.writer_input = wi
        why = _refusal(s, art, "amina@x.ng", on, box)
        assert any("written when it was \u2018Kept\u2019" in r for r in why)
        with pytest.raises(AccessError, match="write a new update"):
            publish(s, art, "amina@x.ng", on, box, backend)
        assert backend.updates == {}


def test_rating_moved_on_promise_tracker_since_the_last_refresh(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    """Our snapshot is a day old; the backend is authoritative and refuses (409)."""
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        backend.ratings[str(art.promise_id)] = "stalled"
        with pytest.raises(AccessError, match="now rates this promise \u2018Stalled\u2019"):
            publish(s, art, "amina@x.ng", on, box, backend)
        assert backend.updates == {} and submissions.submission_for(s, art.article_id) is None
        failed = s.scalars(select(AuditLog).where(AuditLog.action == "pt_update.failed")).one()
        assert failed.after is not None and failed.after["error"] == "rating_moved"


def test_a_rerating_update_changes_the_rating_with_scope_and_confirmation(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        rerate(art, "kept", "Kept")
        plan = submissions.rating_plan(s, art)
        assert (plan.before, plan.after, plan.rerates) == ("not_yet_rated", "kept", True)
        # 1. a token without the rate scope can't
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        why = _refusal(s, art, "amina@x.ng", on, box)
        assert any("updates:rate" in r for r in why), why
        # 2. with the scope, the second confirmation is still required
        backend.tokens[TOKEN].scopes.append("updates:rate")
        tok = with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        assert "updates:rate" in tok.scopes
        assert _refusal(s, art, "amina@x.ng", on, box) == []
        with pytest.raises(AccessError, match="confirm the rating change"):
            publish(s, art, "amina@x.ng", on, box, backend)
        assert backend.updates == {}
        # 3. confirmed: published, and the promise is now Kept
        sub = publish(s, art, "amina@x.ng", on, box, backend, rating_confirmed=True)
        body = json.loads(backend.requests[-1].content)
        assert (body["status"], body["previous_status"]) == ("kept", "not_yet_rated")
        assert body["rating_source_url"] == body["sources"][0]["url"]
        assert (
            body["body_markdown"].rstrip().endswith("This promise is now rated, \u2018KEPT.\u2019")
        )
        assert (sub.rating_from, sub.rating_to) == ("not_yet_rated", "kept")
        assert backend.rating(str(art.promise_id)) == "kept"
        # 4. unpublishing it restores the previous rating
        st = submissions.unpublish(
            s,
            art,
            actor=user(s, "amina@x.ng"),
            cfg=on,
            box=box,
            client_for=factory_for(backend, on),
            now=NOW,
        )
        assert st.promise_status == "not_yet_rated"
        assert backend.rating(str(art.promise_id)) == "not_yet_rated"


def test_no_update_sets_a_promise_back_to_not_yet_rated() -> None:
    plan = submissions.RatingPlan(before="kept", after="not_yet_rated", live="kept")
    assert any("Not Yet Rated" in r for r in plan.issues())
    assert submissions.RatingPlan(before="kept", after="kept", live="kept").issues() == []


def test_archived_meter_or_removed_promise_is_refused(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        idx = s.get(PromiseIndex, art.promise_id)
        meter = s.get(Meter, art.meter_id)
        assert idx is not None and meter is not None
        assert submissions.target_blockers(s, art) == []
        idx.present, idx.removed_at = False, NOW
        meter.registry_status = "archived"
        why = submissions.target_blockers(s, art)
        assert any("archived" in r for r in why)
        assert any("no longer on Promise Tracker" in r for r in why)


def test_for_promise_page_only_unlinks_the_promise_itself() -> None:
    url = "https://promisetracker.ng/blog/abc"
    md = f"See [the report](https://punchng.com/a). [This promise]({url}/) is rated, X."
    assert submissions.for_promise_page(md, url) == (
        "See [the report](https://punchng.com/a). This promise is rated, X."
    )
    assert submissions.for_promise_page(md, "") == md


def _refusal(
    s: Session, art: Article, email: str, conf: AppConfig, box: TokenBox | None
) -> list[str]:
    return submissions.blockers(s, art, user(s, email), conf, NOW, box=box)


def test_who_may_publish(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    cfg: AppConfig,  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        backend.tokens[TOKEN].meter_ids.append(str(world["kano"]))
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        with_token(s, "bayo@x.ng", OTHER, box, backend, on)
        admin = user(s, "admin@x.ng")
        # superadmins aren't exempt: no assignment → no send (even with a covering token)
        backend.tokens["ptsub_" + "s" * 40] = FakeToken(
            meter_ids=[str(METER_ID)], email="admin@x.ng"
        )
        with_token(s, "admin@x.ng", "ptsub_" + "s" * 40, box, backend, on)
        assert any("assigned" in r for r in _refusal(s, art, "admin@x.ng", on, box))
        # another meter's coordinator: not assigned, and the token doesn't cover it
        bayo = _refusal(s, art, "bayo@x.ng", on, box)
        assert any("assigned" in r for r in bayo) and any("doesn't cover" in r for r in bayo)
        # switched off (the shipped config)
        assert any("switched off" in r for r in _refusal(s, art, "amina@x.ng", cfg, box))
        off = with_submissions(cfg, enabled=False)
        assert any("switched off" in r for r in _refusal(s, art, "amina@x.ng", off, box))
        assert any("PM_TOKEN_KEY" in r for r in _refusal(s, art, "amina@x.ng", on, None))
        # a temporary cover whose window has ended can't send
        access.revoke(
            s,
            assignment_id=access.active_assignments(
                s, NOW, meter_id=METER_ID, user_id=user(s, "amina@x.ng").user_id
            )[0].assignment_id,
            actor=admin,
            now=NOW,
        )
        bayo_user = user(s, "bayo@x.ng")
        access.grant_temporary(
            s,
            meter_id=METER_ID,
            user=bayo_user,
            starts_at=NOW - timedelta(days=3),
            ends_at=NOW - timedelta(hours=1),
            reason="leave",
            actor=admin,
            now=NOW - timedelta(days=3),
        )
        assert any("assigned" in r for r in _refusal(s, art, "bayo@x.ng", on, box))
        assert any("assigned" in r for r in _refusal(s, art, "amina@x.ng", on, box))


def test_unapproved_or_failing_qa_is_not_sent(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = s.get(Article, world["article"])
        assert art is not None
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        assert _refusal(s, art, "amina@x.ng", on, box) == [
            "only approved articles can be published"
        ]
        art = approved(s, world, on)
        art.body_markdown += " Sadly."  # tampered after approval
        assert any("fails QA" in r for r in _refusal(s, art, "amina@x.ng", on, box))


def test_backend_refusal_is_audited_and_nothing_stored(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        backend.tokens[TOKEN].meter_ids.clear()  # backend narrowed the scope since
        with pytest.raises(AccessError, match="doesn't cover"):
            publish(s, art, "amina@x.ng", on, box, backend)
        assert s.scalars(select(PtSubmission)).first() is None
        assert art.state == "approved"
        failed = s.scalars(select(AuditLog).where(AuditLog.action == "pt_update.failed")).one()
        assert failed.after is not None and failed.after["status"] == 403


# ----------------------------------------------------------------------------- polling


def test_poll_reports_an_editor_take_down(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    make = factory_for(backend, on)
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        res = submissions.poll(s, on, box=box, client_for=make, now=NOW)
        assert res.checked == 1 and res.changed == {}
        backend.editor_unpublish(sub.remote_id, note="Duplicate")
        res = submissions.poll(s, on, box=box, client_for=make, now=NOW)
        assert (sub.remote_state, sub.reviewer_note) == ("rejected", "Duplicate")
        assert res.changed[METER_ID][0].startswith(
            "Taken down from Promise Tracker by a Promise Tracker editor:"
        )
        # nothing live any more
        assert submissions.poll(s, on, box=box, client_for=make, now=NOW).checked == 0


def test_poll_reports_an_editor_edit_once(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    make = factory_for(backend, on)
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        backend.editor_edit(sub.remote_id, status="stalled")
        res = submissions.poll(s, on, box=box, client_for=make, now=NOW)
        line = res.changed[METER_ID][0]
        assert line.startswith("Edited on Promise Tracker by an editor:")
        assert "\u2018Stalled\u2019" in line
        assert sub.remote_edited_at is not None and sub.remote_state == "published"
        assert submissions.poll(s, on, box=box, client_for=make, now=NOW).changed == {}


def test_poll_without_a_live_token_records_why(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    make = factory_for(backend, on)
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        submissions.remove_token(s, user(s, "amina@x.ng"), NOW)
        res = submissions.poll(s, on, box=box, client_for=make, now=NOW)
        assert res.checked == 0 and res.errors and sub.error
        assert (
            submissions.poll(
                s, with_submissions(on, enabled=False), box=box, client_for=make, now=NOW
            ).errors
            == []
        )


# ----------------------------------------------------------------------------- daily run


def test_daily_run_polls_and_tells_the_coordinator(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    make = factory_for(backend, on)
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        s.commit()
        backend.editor_unpublish(sub.remote_id, note="Needs a second source")
        mailer = MemoryMailer()
        deps = PipelineDeps(
            api=cast(Any, None),
            llm=FakeLLM(),
            mailer=mailer,
            admin_email="admin@x.ng",
            token_box=box,
            submission_client=make,
        )
        daily = DailyRun(s, on, deps, now=NOW, clock=lambda: NOW)
        daily.submissions_poll()
        daily.notify()
        assert daily.report.stats["submissions"] == {"checked": 1, "changed": 1, "errors": 0}
        [(to, _subject, body)] = [m for m in mailer.sent if "to review" in m[1]]
        assert to == ["amina@x.ng"]
        assert "SENT   Taken down from Promise Tracker" in body and "Needs a second source" in body


def test_our_published_update_is_never_a_house_style_example(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    from promise_monitor.house_style import house_examples

    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        # the next refresh sees our update (and a staff one) on the promise's timeline
        idx = s.get(PromiseIndex, art.promise_id)
        assert idx is not None
        old = s.get(PromiseSnapshot, idx.latest_snapshot_id)
        assert old is not None
        words = " ".join(["word"] * 60)
        mine = f"Ours {words}. This promise is rated, \u2018NOT YET RATED.\u2019"
        staff = f"Staff {words}. This promise is rated, \u2018NOT YET RATED.\u2019"
        updates = [
            {"update_id": sub.remote_id, "text": mine, "created_at": "2026-11-27T09:00:00Z"},
            {"update_id": "staff-1", "text": staff, "created_at": "2026-11-26T09:00:00Z"},
        ]
        snap = PromiseSnapshot(
            promise_id=old.promise_id,
            meter_id=old.meter_id,
            run_id=old.run_id,
            captured_at=NOW,
            title=old.title,
            status=old.status,
            category=old.category,
            content={**old.content, "updates": updates},
            fingerprint="f",
            content_hash="h",
        )
        s.add(snap)
        s.flush()
        idx.latest_snapshot_id = snap.snapshot_id
        examples = house_examples(s, art.meter_id, 100)
        assert any(e.startswith("Staff") for e in examples)
        assert not any(e.startswith("Ours") for e in examples)


def test_a_key_without_a_matching_email_cannot_publish_or_unpublish(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    """A key saved before the email check (or whose account email changed) is not trusted."""
    with factory() as s:
        art = approved(s, world, on)
        tok = with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        assert tok.holder_email == "amina@x.ng"
        tok.holder_email = None
        assert any(
            "isn't linked to your email" in r for r in _refusal(s, art, "amina@x.ng", on, box)
        )
        tok.holder_email = "amina@x.ng"
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        tok.holder_email = None
        why = submissions.unpublish_blockers(s, art, user(s, "amina@x.ng"), on, NOW)
        assert any("isn't linked to your email" in r for r in why)
        assert sub.remote_state == "published"


# ----------------------------------------------------------------------------- security review


def _cover(s: Session, email: str) -> None:
    """Give ``email`` a temporary cover on the President meter (now → +1 day)."""
    access.grant_temporary(
        s,
        meter_id=METER_ID,
        user=user(s, email),
        starts_at=NOW - timedelta(hours=1),
        ends_at=NOW + timedelta(days=1),
        reason="leave",
        actor=user(s, "admin@x.ng"),
        now=NOW,
    )


def test_unknown_outcome_keeps_a_reservation_and_never_publishes_twice(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        backend.tokens[OTHER].meter_ids.append(str(METER_ID))
        with_token(s, "bayo@x.ng", OTHER, box, backend, on)
        _cover(s, "bayo@x.ng")
        # every attempt times out on our side (5xx): outcome unknown
        backend.fail_next = [503] * (on.tunables.api.max_retries + 1)
        with pytest.raises(AccessError, match="Not sure it was published"):
            publish(s, art, "amina@x.ng", on, box, backend)
        sub = submissions.submission_for(s, art.article_id)
        assert sub is not None and sub.remote_state == "sending"
        # nobody else can publish it meanwhile (another coordinator, own key)
        assert any("unknown outcome" in r for r in _refusal(s, art, "bayo@x.ng", on, box))
        with pytest.raises(AccessError):
            publish(s, art, "bayo@x.ng", on, box, backend)
        # the same person retries with the same key: published exactly once
        assert _refusal(s, art, "amina@x.ng", on, box) == []
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        assert sub.remote_state == "published" and len(backend.updates) == 1
        assert not sub.remote_id.startswith("pending:")


def test_lost_answer_after_the_backend_published_is_recovered_on_retry(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    """Promise Tracker published it but every answer was lost: the retry finds the same update."""
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        real = backend.handle

        def lose_answers(request: Any) -> Any:
            resp = real(request)
            if request.method == "POST":
                return _env_503()
            return resp

        backend.handle = lose_answers  # type: ignore[method-assign]
        with pytest.raises(AccessError, match="Not sure"):
            publish(s, art, "amina@x.ng", on, box, backend)
        assert len(backend.updates) == 1  # it IS live
        backend.handle = real  # type: ignore[method-assign]
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        assert sub.remote_state == "published" and len(backend.updates) == 1


def _env_503() -> Any:
    import httpx

    return httpx.Response(503, json={"success": False, "data": None, "message": "down"})


def test_a_definite_refusal_releases_the_reservation(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        backend.promise_meters.clear()  # backend: promise not on this meter → 422
        with pytest.raises(AccessError, match="refused the update"):
            publish(s, art, "amina@x.ng", on, box, backend)
        assert submissions.submission_for(s, art.article_id) is None


def test_admin_reset_disable_or_role_change_revokes_the_users_keys(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        tok = with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        n = submissions.revoke_all_tokens(
            s, user(s, "amina@x.ng"), actor=user(s, "admin@x.ng"), now=NOW, reason="password reset"
        )
        assert n == 1 and tok.revoked_at == NOW
        assert submissions.active_token(s, user(s, "amina@x.ng").user_id, NOW) is None
        assert any("API key first" in r for r in _refusal(s, art, "amina@x.ng", on, box))
        assert s.scalars(select(AuditLog).where(AuditLog.action == "pt_token.revoke")).one()


def test_key_rotation_keeps_checking_and_unpublishing_older_updates(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    make = factory_for(backend, on)
    with factory() as s:
        art = approved(s, world, on)
        first = with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        sub = publish(s, art, "amina@x.ng", on, box, backend)
        with_token(s, "amina@x.ng", SECOND, box, backend, on)  # routine rotation
        assert submissions.poll(s, on, box=box, client_for=make, now=NOW).checked == 1
        assert sub.error is None
        assert submissions.key_for_update(s, sub, user(s, "amina@x.ng"), NOW) is first
        submissions.unpublish(
            s, art, actor=user(s, "amina@x.ng"), cfg=on, box=box, client_for=make, now=NOW
        )
        assert backend.updates[sub.remote_id]["state"] == "unpublished"


def test_only_the_publisher_can_unpublish(
    factory: sessionmaker[Session],  # noqa: F811
    world: dict[str, Any],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s:
        art = approved(s, world, on)
        with_token(s, "amina@x.ng", TOKEN, box, backend, on)
        backend.tokens[OTHER].meter_ids.append(str(METER_ID))
        with_token(s, "bayo@x.ng", OTHER, box, backend, on)
        _cover(s, "bayo@x.ng")
        publish(s, art, "amina@x.ng", on, box, backend)
        why = submissions.unpublish_blockers(s, art, user(s, "bayo@x.ng"), on, NOW)
        assert any("only the person who published it" in r for r in why)


def test_api_keys_must_be_plain_ascii(
    factory: sessionmaker[Session],  # noqa: F811
    on: AppConfig,
    box: TokenBox,
    backend: FakeSubmissionBackend,
) -> None:
    with factory() as s, pytest.raises(AccessError, match="doesn't look like"):
        with_token(s, "amina@x.ng", "ptsub_" + "é" * 40, box, backend, on)
